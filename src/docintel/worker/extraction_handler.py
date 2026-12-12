"""Async job processing: SQS message -> claim -> extract -> persist -> notify (Phase 4).

Delivery is at-least-once, so every step is safe to repeat:

* **Claim** is a compare-and-set ``STAGED -> PROCESSING``. A duplicate delivery finds nothing to
  claim and is acked. A *redelivered* message (receive count > 1) may also reclaim a job stuck in
  ``PROCESSING``: the runner's visibility heartbeat stops only when a worker dies, so a redelivery
  while PROCESSING means the previous owner is gone.
* **Transient failures** (provider overload, deadline, DB/S3 hiccups) put the job back to
  ``STAGED`` and reschedule the message with backoff. On the last allowed receive the job is marked
  ``FAILED`` instead, so its state never silently diverges from the DLQ.
* **Provider outages** (``UPSTREAM_UNAVAILABLE``) are the exception: they re-publish a fresh,
  delayed message instead of spending receives, for up to ``upstream_retry_window_s`` of job age.
  An outage can last hours; three receives last ~95 s.
* **Permanent failures** (bad output, rejected request, missing source) mark ``FAILED`` and ack.

Every Gemini attempt is written to ``llm_call_audit`` on every path, success or not.
"""

import time
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog
from botocore.exceptions import ClientError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docintel.aws import AWS_ERRORS
from docintel.domain.errors import (
    DependencyUnavailableError,
    DocIntelError,
    ExtractionFailedError,
    ExtractionTimeoutError,
    UpstreamUnavailableError,
)
from docintel.domain.job import EventStage, JobStatus
from docintel.domain.messages import AuditReplay, JobSubmitted
from docintel.extraction.envelope import ResultEnvelope, save_envelope
from docintel.extraction.pipeline import Attempt, ExtractionPipeline
from docintel.ingestion.staging import DocumentStore
from docintel.messaging import AuditReplayQueue, JobQueue
from docintel.persistence.errors import database_errors_as_unavailable
from docintel.persistence.events import notify_job_event
from docintel.persistence.models import ExtractionResult, Job
from docintel.persistence.replay import (
    attempt_record,
    hand_off_for_replay,
    insert_attempts_idempotently,
    result_values,
)
from docintel.persistence.repositories import (
    EventRepository,
    JobRepository,
    ResultRepository,
)
from docintel.schemas.registry import get_schema
from docintel.settings import Settings
from docintel.worker.handler import RetryLaterError

log = structlog.get_logger(__name__)

RETRYABLE = (UpstreamUnavailableError, ExtractionTimeoutError, DependencyUnavailableError)
_MAX_BACKOFF_S = 900


def _now() -> datetime:
    return datetime.now(UTC)


def retry_delay_s(receive_count: int) -> int:
    """30 s, 60 s, 120 s, ... capped at 15 min: gives an overloaded provider room to recover."""
    return int(min(_MAX_BACKOFF_S, 30 * 2 ** (receive_count - 1)))


class SourceMissingError(ExtractionFailedError):
    title = "Source document missing"


class ExtractionHandler:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        store: DocumentStore,
        pipeline: ExtractionPipeline | None,
        replay: AuditReplayQueue | None = None,
        requeue: JobQueue | None = None,  # provider outages re-publish here (see below)
    ) -> None:
        self._settings = settings
        self._requeue = requeue
        self._replay = replay or AuditReplayQueue(None, None)
        self._session_factory = session_factory
        self._store = store
        self._pipeline = pipeline

    def blocked_for(self) -> float:
        """Worker gate: > 0 while every model's circuit breaker is open."""
        return self._pipeline.blocked_for() if self._pipeline is not None else 0.0

    async def handle(self, message: Mapping[str, Any]) -> None:
        # An unparseable body raises: after max receives SQS moves it to the DLQ, where it is kept
        # for inspection instead of being silently dropped.
        submitted = JobSubmitted.model_validate_json(message["Body"])
        receive_count = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        with structlog.contextvars.bound_contextvars(job_id=str(submitted.job_id)):
            job = await self._claim(submitted.job_id, receive_count)
            if job is None:
                log.info("job_not_claimable")  # duplicate delivery or already terminal: ack
                return
            # A previous run may have finished extracting but failed to persist (ADR-05): its
            # result is in S3, so persist that instead of paying for the model call again.
            recovered = await self._saved_result(job)
            if recovered is not None:
                log.info("result_recovered_from_copy")
                await self._persist_completion(job, [], recovered)
                await self._discard_source(job)
                return
            final_attempt = receive_count >= self._settings.worker_max_receives
            attempts: list[Attempt] = []
            try:
                if self._pipeline is None:
                    raise UpstreamUnavailableError("Extraction is not configured on this worker.")
                document = await self._load_source(job)
                outcome = await self._pipeline.run(
                    document=document,
                    mime_type=job.mime_type,
                    spec=get_schema(job.schema_id),
                    deadline=time.monotonic() + self._settings.worker_job_deadline_s,
                    attempts=attempts,
                )
            except DocIntelError as exc:
                if isinstance(exc, UpstreamUnavailableError) and await self._requeue_for_provider(
                    job, attempts, exc, message
                ):
                    return  # a fresh, delayed message carries the job; ack this one
                retry = isinstance(exc, RETRYABLE) and not final_attempt
                await self._record_failure(
                    job, attempts, exc, retry=retry, receive_count=receive_count
                )
                if retry:
                    raise RetryLaterError(
                        exc.code.value, delay_s=retry_delay_s(receive_count)
                    ) from exc
                return
            envelope = ResultEnvelope.build(job, outcome, completed_at=_now())
            await save_envelope(self._store, envelope)  # before the database write
            await self._persist_completion(job, attempts, envelope)
            await self._discard_source(job)
            log.info(
                "async_extraction_completed",
                validity=outcome.validity.adjusted,
                attempts=len(attempts),
                cost_usd=str(outcome.cost_usd),
            )

    async def _requeue_for_provider(
        self,
        job: Job,
        attempts: list[Attempt],
        error: DocIntelError,
        message: Mapping[str, Any],
    ) -> bool:
        """Provider outage: retry without spending an SQS receive.

        With only ``worker_max_receives`` (3) receives and 30/60 s backoff, a provider outage
        longer than ~95 s failed every queued job: the breakers reopen to probes after 30 s, each
        probe round lets queued jobs through, and each failure burns a receive (found by the Phase 8
        outage drill). Instead, the job goes back to STAGED and a *new* message is published with a
        delay, so the receive count starts over; the budget is the job's age
        (``upstream_retry_window_s``), not a receive count. If publishing fails, fall back to the
        normal path: the original message comes back, and the reaper covers a lost message.
        """
        if self._requeue is None:
            return False
        age_s = (_now() - job.created_at).total_seconds()
        if age_s >= self._settings.upstream_retry_window_s:
            return False  # give up through the normal receive-count path
        tries = job.attempt_count or 1
        delay = retry_delay_s(tries)
        await self._record_failure(job, attempts, error, retry=True, receive_count=tries)
        request_id = message.get("MessageAttributes", {}).get("request_id", {}).get("StringValue")
        try:
            await self._requeue.publish(
                JobSubmitted(job_id=job.id, schema_id=job.schema_id),
                request_id=request_id,
                delay_s=delay,
            )
        except AWS_ERRORS as exc:
            log.warning("provider_requeue_failed", exc_info=True)
            raise RetryLaterError(error.code.value, delay_s=delay) from exc
        log.warning("provider_unavailable_requeued", delay_s=delay, tries=tries, age_s=int(age_s))
        return True

    # ------------------------------------------------------------------ steps
    async def _claim(self, job_id: uuid.UUID, receive_count: int) -> Job | None:
        from_states = [JobStatus.STAGED]
        if receive_count > 1:
            from_states.append(JobStatus.PROCESSING)  # previous owner died mid-run
        now = _now()
        try:
            with database_errors_as_unavailable():
                async with self._session_factory() as session, session.begin():
                    job = await JobRepository(session).transition(
                        job_id,
                        from_states=from_states,
                        to_state=JobStatus.PROCESSING,
                        started_at=now,
                        attempt_count=Job.attempt_count + 1,
                    )
                    if job is not None:
                        await self._event(
                            session,
                            job.id,
                            EventStage.GEMINI_PROCESSING,
                            now,
                            {"receive_count": receive_count},
                        )
                    return job
        except DependencyUnavailableError as exc:
            raise RetryLaterError(
                "database unavailable", delay_s=retry_delay_s(receive_count)
            ) from exc

    async def _load_source(self, job: Job) -> bytes:
        try:
            return await self._store.get(job.s3_key)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                raise SourceMissingError(
                    "The staged document no longer exists (expired or deleted)."
                ) from exc
            raise DependencyUnavailableError("Document storage is unavailable.") from exc
        except AWS_ERRORS as exc:
            raise DependencyUnavailableError("Document storage is unavailable.") from exc

    async def _saved_result(self, job: Job) -> ResultEnvelope | None:
        try:
            raw = await self._store.get_result(job.id)
        except AWS_ERRORS:
            log.warning("result_copy_lookup_failed", exc_info=True)  # extract again: safe, costs
            return None
        return ResultEnvelope.model_validate_json(raw) if raw is not None else None

    async def _persist_completion(
        self, job: Job, attempts: list[Attempt], envelope: ResultEnvelope
    ) -> None:
        now = envelope.completed_at
        try:
            with database_errors_as_unavailable():
                async with self._session_factory() as session, session.begin():
                    jobs = JobRepository(session)
                    await jobs.transition(
                        job.id, from_states=[JobStatus.PROCESSING], to_state=JobStatus.VALIDATING
                    )
                    await jobs.transition(
                        job.id,
                        from_states=[JobStatus.VALIDATING],
                        to_state=JobStatus.COMPLETED,
                        completed_at=now,
                        duration_ms=_duration_ms(job, now),
                    )
                    ResultRepository(session).add(ExtractionResult(**result_values(envelope)))
                    # Idempotent: a replay may already have written some of these attempts.
                    await insert_attempts_idempotently(
                        session, job.id, [attempt_record(a) for a in attempts]
                    )
                    await self._event(session, job.id, EventStage.VALIDATED, now)
                    await self._event(
                        session,
                        job.id,
                        EventStage.COMPLETED,
                        now,
                        {"document_validity_score": envelope.document_validity_score},
                    )
        except DependencyUnavailableError as exc:
            # The job stays PROCESSING; the redelivery reclaims it and persists from the S3 copy
            # (no second model call). The attempts go to the replay queue now.
            log.error("result_persist_failed", exc_info=True)
            await self._replay_attempts(job, attempts)
            raise RetryLaterError("database unavailable", delay_s=retry_delay_s(1)) from exc

    async def _record_failure(
        self,
        job: Job,
        attempts: list[Attempt],
        error: DocIntelError,
        *,
        retry: bool,
        receive_count: int,
    ) -> None:
        now = _now()
        try:
            with database_errors_as_unavailable():
                async with self._session_factory() as session, session.begin():
                    jobs = JobRepository(session)
                    if retry:
                        await jobs.transition(
                            job.id, from_states=[JobStatus.PROCESSING], to_state=JobStatus.STAGED
                        )
                        await self._event(
                            session,
                            job.id,
                            EventStage.RETRY_SCHEDULED,
                            now,
                            {
                                "error_code": error.code.value,
                                "retry_in_s": retry_delay_s(receive_count),
                            },
                        )
                    else:
                        await jobs.transition(
                            job.id,
                            from_states=[JobStatus.PROCESSING],
                            to_state=JobStatus.FAILED,
                            error_code=error.code.value,
                            error_detail=error.detail,
                            completed_at=now,
                            duration_ms=_duration_ms(job, now),
                        )
                        await self._event(
                            session,
                            job.id,
                            EventStage.FAILED,
                            now,
                            {"error_code": error.code.value},
                        )
                    await insert_attempts_idempotently(
                        session, job.id, [attempt_record(a) for a in attempts]
                    )
        except DependencyUnavailableError as exc:
            log.error("failure_persist_failed", exc_info=True)
            await self._replay_attempts(job, attempts)
            raise RetryLaterError(
                "database unavailable", delay_s=retry_delay_s(receive_count)
            ) from exc
        log.warning(
            "async_extraction_failed",
            error_code=error.code.value,
            will_retry=retry,
            receive_count=receive_count,
        )

    async def _replay_attempts(self, job: Job, attempts: list[Attempt]) -> None:
        if attempts:  # the job row exists; only the audit trail needs a later write
            await hand_off_for_replay(
                self._replay,
                AuditReplay(job_id=job.id, attempts=[attempt_record(a) for a in attempts]),
            )

    async def _discard_source(self, job: Job) -> None:
        try:
            await self._store.delete(job.s3_key)  # COMPLETED: source no longer needed
        except Exception:
            log.warning("staged_object_cleanup_failed", exc_info=True)  # lifecycle rule backstop

    @staticmethod
    async def _event(
        session: AsyncSession,
        job_id: uuid.UUID,
        stage: EventStage,
        at: datetime,
        payload: dict[str, Any] | None = None,
    ) -> None:
        EventRepository(session).add(job_id, stage, at=at, payload=payload)
        await session.flush()
        await notify_job_event(session, job_id)  # delivered on commit


def _duration_ms(job: Job, now: datetime) -> int:
    return int((now - job.created_at).total_seconds() * 1000)
