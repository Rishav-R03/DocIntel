"""The S3 copy of a finished result: ``results/{job_id}.json`` (ADR-05).

Written *before* the database transaction, so a completed extraction survives a database failure:
the worker's retry persists it from here instead of paying for the model call again, and
``GET /jobs/{id}`` can answer from here while the database is down. Carries the job metadata the
status response needs, including ``client_id`` for the same visibility check.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

import structlog
from pydantic import BaseModel, ConfigDict

from docintel.aws import AWS_ERRORS
from docintel.domain.job import JobMode
from docintel.extraction.pipeline import ExtractionOutcome
from docintel.ingestion.staging import DocumentStore
from docintel.persistence.models import Job
from docintel.schemas.common import ExtractionWarning

log = structlog.get_logger(__name__)


class EnvelopeUsage(BaseModel):
    input_tokens: int
    output_tokens: int
    thinking_tokens: int
    estimated_cost_usd: Decimal
    model_ms: int


class ResultEnvelope(BaseModel):
    model_config = ConfigDict(frozen=True)

    v: Literal[1] = 1
    job_id: uuid.UUID
    schema_id: str
    mode: JobMode
    client_id: str | None
    mime_type: str
    size_bytes: int
    page_count: int | None
    created_at: datetime
    completed_at: datetime
    duration_ms: int
    model: str | None
    document_validity_score: float
    model_reported_validity: float
    data: dict[str, Any]
    warnings: list[ExtractionWarning]
    low_confidence_fields: list[str]
    missing_fields: list[str]
    usage: EnvelopeUsage

    @classmethod
    def build(
        cls, job: Job, outcome: ExtractionOutcome, *, completed_at: datetime
    ) -> "ResultEnvelope":
        return cls(
            job_id=job.id,
            schema_id=job.schema_id,
            mode=job.mode,
            client_id=job.client_id,
            mime_type=job.mime_type,
            size_bytes=job.size_bytes,
            page_count=job.page_count,
            created_at=job.created_at,
            completed_at=completed_at,
            duration_ms=int((completed_at - job.created_at).total_seconds() * 1000),
            model=outcome.attempts[-1].model if outcome.attempts else None,
            document_validity_score=outcome.validity.adjusted,
            model_reported_validity=outcome.validity.model_reported,
            data=outcome.data,
            warnings=outcome.warnings,
            low_confidence_fields=list(outcome.validity.low_confidence_fields),
            missing_fields=list(outcome.validity.missing_fields),
            usage=EnvelopeUsage(
                input_tokens=outcome.input_tokens,
                output_tokens=outcome.output_tokens,
                thinking_tokens=outcome.thought_tokens,
                estimated_cost_usd=outcome.cost_usd,
                model_ms=outcome.gemini_ms,
            ),
        )


async def save_result_copy(
    store: "DocumentStore", job: Job, outcome: ExtractionOutcome, *, completed_at: datetime
) -> bool:
    return await save_envelope(store, ResultEnvelope.build(job, outcome, completed_at=completed_at))


async def save_envelope(store: "DocumentStore", envelope: ResultEnvelope) -> bool:
    """Best effort: the copy is a safety net, so its failure never fails the extraction."""
    try:
        await store.put_result(envelope.job_id, envelope.model_dump_json().encode())
    except AWS_ERRORS:
        log.warning("result_copy_failed", exc_info=True)
        return False
    return True
