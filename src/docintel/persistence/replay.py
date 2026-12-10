"""Audit replay: building bundles when persistence fails, and applying them idempotently later.

Idempotency, per table:
* ``jobs``: ``INSERT ... ON CONFLICT (id) DO NOTHING``.
* ``job_events``: inserted only when *this* replay inserted the job row, so a second delivery
  (or a job the API managed to write itself) never duplicates the timeline.
* ``extraction_results``: same rule, loaded from the S3 result copy.
* ``llm_call_audit``: ``ON CONFLICT (attempt_id) DO NOTHING``; attempt ids are UUIDv7s generated
  when the attempt happened.
"""

import uuid
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

import structlog
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from docintel.domain.messages import AttemptRecord, AuditReplay, EventRecord, JobRecord
from docintel.extraction.envelope import ResultEnvelope
from docintel.extraction.pipeline import Attempt
from docintel.messaging import AuditReplayQueue
from docintel.persistence.models import ExtractionResult, Job, JobEvent, LlmCallAudit

log = structlog.get_logger(__name__)


def job_record(job: Job) -> JobRecord:
    return JobRecord(
        id=job.id,
        mode=job.mode.value,
        status=job.status.value,
        schema_id=job.schema_id,
        client_id=job.client_id,
        request_id=job.request_id,
        file_name=job.file_name,
        mime_type=job.mime_type,
        size_bytes=job.size_bytes,
        page_count=job.page_count,
        payload_sha256=job.payload_sha256,
        s3_key=job.s3_key,
        attempt_count=job.attempt_count,
        error_code=job.error_code,
        error_detail=job.error_detail,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
        duration_ms=job.duration_ms,
    )


def attempt_record(a: Attempt) -> AttemptRecord:
    return AttemptRecord(
        attempt_id=a.attempt_id,
        attempt=a.attempt,
        model=a.model,
        prompt_version=a.prompt_version,
        input_mode=a.input_mode,
        latency_ms=a.latency_ms,
        outcome=a.outcome,
        at=a.at,
        input_tokens=a.input_tokens,
        output_tokens=a.output_tokens,
        thought_tokens=a.thought_tokens,
        total_tokens=a.total_tokens,
        cost_usd=a.cost_usd,
        http_status=a.http_status,
        error_type=a.error_type,
        finish_status=a.finish_status,
    )


def audit_values(job_id: uuid.UUID, a: AttemptRecord) -> dict[str, Any]:
    return {
        "attempt_id": a.attempt_id,
        "job_id": job_id,
        "attempt": a.attempt,
        "model": a.model,
        "prompt_version": a.prompt_version,
        "input_mode": a.input_mode,
        "prompt_tokens": a.input_tokens,
        "output_tokens": a.output_tokens,
        "thinking_tokens": a.thought_tokens,
        "total_tokens": a.total_tokens,
        "estimated_cost_usd": a.cost_usd,
        "latency_ms": a.latency_ms,
        "outcome": a.outcome,
        "http_status": a.http_status,
        "error_type": a.error_type,
        "finish_reason": a.finish_status,
        "created_at": a.at,
    }


async def insert_attempts_idempotently(
    session: AsyncSession, job_id: uuid.UUID, attempts: Sequence[AttemptRecord]
) -> None:
    if not attempts:
        return
    await session.execute(
        insert(LlmCallAudit)
        .values([audit_values(job_id, a) for a in attempts])
        .on_conflict_do_nothing(index_elements=[LlmCallAudit.attempt_id])
    )


def result_values(envelope: ResultEnvelope) -> dict[str, Any]:
    return {
        "job_id": envelope.job_id,
        "schema_id": envelope.schema_id,
        "result": envelope.data,
        "document_validity_score": Decimal(str(envelope.document_validity_score)),
        "model_reported_validity": Decimal(str(envelope.model_reported_validity)),
        "warnings": [w.model_dump() for w in envelope.warnings],
    }


async def apply_replay(
    session: AsyncSession, bundle: AuditReplay, envelope: ResultEnvelope | None
) -> bool:
    """Apply ``bundle`` inside the caller's transaction. Returns whether the job row was
    inserted by this call (False on a duplicate delivery or when the row already existed)."""
    job_inserted = False
    if bundle.job is not None:
        inserted = await session.execute(
            insert(Job)
            .values(**bundle.job.model_dump())
            .on_conflict_do_nothing(index_elements=[Job.id])
            .returning(Job.id)
        )
        job_inserted = inserted.scalar_one_or_none() is not None
    if job_inserted:
        _add_events(session, bundle.job_id, bundle.events)
        if bundle.persist_result_from_s3 and envelope is not None:
            await session.execute(
                insert(ExtractionResult)
                .values(**result_values(envelope))
                .on_conflict_do_nothing(index_elements=[ExtractionResult.job_id])
            )
    await insert_attempts_idempotently(session, bundle.job_id, bundle.attempts)
    return job_inserted


def _add_events(session: AsyncSession, job_id: uuid.UUID, events: Sequence[EventRecord]) -> None:
    for e in events:
        session.add(JobEvent(job_id=job_id, stage=e.stage, payload=e.payload, created_at=e.at))


async def hand_off_for_replay(queue: AuditReplayQueue, bundle: AuditReplay) -> None:
    """Queue first; if even that fails, the bundle goes to the log stream (no document content,
    only metadata, tokens and cost) so the audit trail is never silently lost."""
    try:
        if await queue.publish(bundle):
            log.warning("audit_replay_enqueued", attempts=len(bundle.attempts))
            return
    except Exception:
        log.error("audit_replay_publish_failed", exc_info=True)
    log.error("audit_fallback", audit_fallback=True, bundle=bundle.model_dump(mode="json"))
