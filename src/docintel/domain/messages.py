"""Queue message contract between the api (producer) and the worker (consumer).

Versioned explicitly: producers and consumers deploy independently, so a consumer must be able to
recognise a message shape it does not understand instead of mis-parsing it.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class JobSubmitted(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["job.submitted"] = "job.submitted"
    v: Literal[1] = 1
    job_id: uuid.UUID
    schema_id: str


# ----------------------------------------------------------------------------- audit replay
class JobRecord(BaseModel):
    """A job row to insert if missing (sync path: the database was down, the row never existed)."""

    model_config = ConfigDict(frozen=True)

    id: uuid.UUID
    mode: str
    status: str
    schema_id: str
    client_id: str | None
    request_id: str
    file_name: str | None
    mime_type: str
    size_bytes: int
    page_count: int | None
    payload_sha256: str
    s3_key: str
    attempt_count: int
    error_code: str | None
    error_detail: str | None
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    duration_ms: int | None


class EventRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    stage: str
    at: datetime
    payload: dict[str, Any] = {}


class AttemptRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempt_id: uuid.UUID  # idempotency key (llm_call_audit unique constraint)
    attempt: int
    model: str
    prompt_version: str
    input_mode: str
    latency_ms: int
    outcome: str
    at: datetime
    input_tokens: int | None = None
    output_tokens: int | None = None
    thought_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: Decimal | None = None
    http_status: int | None = None
    error_type: str | None = None
    finish_status: str | None = None


class AuditReplay(BaseModel):
    """Everything a failed persistence step couldn't write, for the replay consumer.

    Never carries extraction data: the result lives in S3 (``results/{job_id}.json``) and is read
    from there when ``persist_result_from_s3`` is set. Applying the same message twice is a no-op.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["audit.replay"] = "audit.replay"
    v: Literal[1] = 1
    job_id: uuid.UUID
    job: JobRecord | None = None  # only when the job row itself may be missing (sync path)
    events: list[EventRecord] = []  # inserted only together with a newly inserted job row
    attempts: list[AttemptRecord] = []
    persist_result_from_s3: bool = False
