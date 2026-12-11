"""Stuck-job reaper: makes sure no job stays non-terminal forever.

How a job gets stuck:
* STAGED with no queue message: the process died between committing the job and publishing its
  message (Phase 2, D7), or a message was consumed without being processed (seen live in Phase 4,
  when a stale worker image deleted messages).
* PROCESSING / VALIDATING with nobody working on it: the worker was killed mid-job on every
  delivery (e.g. OOM on one document) until SQS moved the message to the DLQ, so the handler never
  reached its "mark FAILED on the last receive" path.

Rules, per run ("idle" = latest event, or creation, older than ``stuck_after``; that threshold is
above the longest *legitimate* silence, 15 min retry backoff + visibility timeout, and far above
the 120 s job deadline, so a job that is backing off or running is never touched):
* Idle async STAGED, younger than ``give_up_after``: re-enqueue it. A duplicate message is
  harmless: the worker's claim is compare-and-set, so only one delivery can process it.
* Idle async STAGED, older: mark FAILED (``STUCK_EXPIRED``); its staged source is about to expire
  (S3 lifecycle), so it could not be processed anyway.
* Idle PROCESSING / VALIDATING: mark FAILED (``PROCESSING_ABANDONED``). Not re-enqueued: the likely
  cause is a document that kills the worker, and retrying it would only crash more workers.

Runs inside every worker, every few minutes, but a Postgres advisory lock lets exactly one instance
reap at a time: no extra scheduler or service to operate.
"""

import asyncio
import contextlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docintel.domain.job import EventStage, JobStatus
from docintel.domain.messages import JobSubmitted
from docintel.messaging import JobQueue
from docintel.persistence.events import notify_job_event
from docintel.persistence.repositories import EventRepository, JobRepository

log = structlog.get_logger(__name__)

REAPER_LOCK_ID = 7_301_984_222  # distinct from the migration lock
_BATCH = 100

_STUCK_JOBS = text(
    """
    SELECT j.id, j.status, j.schema_id, j.request_id, j.created_at
    FROM jobs j
    WHERE ((j.status = 'STAGED' AND j.mode = 'ASYNC') OR j.status IN ('PROCESSING', 'VALIDATING'))
      AND COALESCE(
            (SELECT max(e.created_at) FROM job_events e WHERE e.job_id = j.id), j.created_at
          ) < :cutoff
    ORDER BY j.created_at
    LIMIT :batch
    """
)


@dataclass(frozen=True)
class ReapReport:
    ran: bool  # False when another instance holds the lock
    requeued: int = 0
    expired: int = 0
    abandoned: int = 0


async def reap_stuck_jobs(
    session_factory: async_sessionmaker[AsyncSession],
    queue: JobQueue,
    *,
    stuck_after: timedelta,
    give_up_after: timedelta,
    now: datetime | None = None,
) -> ReapReport:
    now = now or datetime.now(UTC)
    requeued = expired = abandoned = 0
    async with session_factory() as session, session.begin():
        # Transaction-scoped: released automatically on commit/rollback, even if we crash.
        locked = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(:id)"), {"id": REAPER_LOCK_ID}
        )
        if not locked:
            return ReapReport(ran=False)
        rows = (
            await session.execute(_STUCK_JOBS, {"cutoff": now - stuck_after, "batch": _BATCH})
        ).all()
        jobs, events = JobRepository(session), EventRepository(session)
        for job_id, status, schema_id, request_id, created_at in rows:
            if status != JobStatus.STAGED:
                if await _fail(
                    jobs,
                    events,
                    job_id,
                    from_state=JobStatus(status),
                    code="PROCESSING_ABANDONED",
                    detail="Processing stopped without a result (the worker likely crashed).",
                    now=now,
                ):
                    abandoned += 1
            elif now - created_at > give_up_after:
                if await _fail(
                    jobs,
                    events,
                    job_id,
                    from_state=JobStatus.STAGED,
                    code="STUCK_EXPIRED",
                    detail="Job was stuck with no queue message past its recovery window.",
                    now=now,
                ):
                    expired += 1
            else:
                await queue.publish(
                    JobSubmitted(job_id=job_id, schema_id=schema_id), request_id=request_id
                )
                events.add(job_id, EventStage.REQUEUED, at=now, payload={"reason": "stuck"})
                requeued += 1
            await session.flush()
            await notify_job_event(session, job_id)
    if requeued or expired or abandoned:
        log.warning("stuck_jobs_reaped", requeued=requeued, expired=expired, abandoned=abandoned)
    return ReapReport(ran=True, requeued=requeued, expired=expired, abandoned=abandoned)


async def _fail(
    jobs: JobRepository,
    events: EventRepository,
    job_id: uuid.UUID,
    *,
    from_state: JobStatus,
    code: str,
    detail: str,
    now: datetime,
) -> bool:
    # Compare-and-set: if a worker moved the job on since the SELECT, this is a no-op.
    updated = await jobs.transition(
        job_id,
        from_states=[from_state],
        to_state=JobStatus.FAILED,
        error_code=code,
        error_detail=detail,
        completed_at=now,
    )
    if updated is None:
        return False
    events.add(job_id, EventStage.FAILED, at=now, payload={"error_code": code})
    return True


async def reaper_loop(
    session_factory: async_sessionmaker[AsyncSession],
    queue: JobQueue,
    *,
    interval_s: float,
    stuck_after: timedelta,
    give_up_after: timedelta,
    stop: asyncio.Event,
) -> None:
    while not stop.is_set():
        try:
            await reap_stuck_jobs(
                session_factory, queue, stuck_after=stuck_after, give_up_after=give_up_after
            )
        except Exception:
            log.warning("reaper_run_failed", exc_info=True)  # next run will try again
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
