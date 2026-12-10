"""Nightly data retention: ``python -m docintel.maintenance.retention``.

* Terminal jobs (COMPLETED / FAILED) older than ``result_retention_days`` are deleted; their events
  and results go with them (ON DELETE CASCADE). In-flight jobs are never touched, however old:
  those are a reaper's problem, not retention's.
* ``llm_call_audit`` rows are kept longer (``audit_retention_days``, 13 months) for cost reporting.
* S3 needs nothing here: lifecycle rules expire staged sources (1 day) and result copies (7 days).

Deletes run in small batches, each its own short transaction, so the job never holds long locks
on tables the API and worker are writing to.

Runs as a one-off ECS task on an EventBridge Scheduler cron (infra/envs/dev), with the API image.
"""

import asyncio
from dataclasses import dataclass

import structlog
from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from docintel.logging import configure_logging
from docintel.persistence.db import create_engine
from docintel.settings import Settings, get_settings

log = structlog.get_logger(__name__)

_DELETE_JOBS = text(
    """
    DELETE FROM jobs WHERE id IN (
        SELECT id FROM jobs
        WHERE status IN ('COMPLETED', 'FAILED')
          AND created_at < now() - make_interval(days => :days)
        LIMIT :batch
    )
    """
)
_DELETE_AUDIT = text(
    """
    DELETE FROM llm_call_audit WHERE id IN (
        SELECT id FROM llm_call_audit
        WHERE created_at < now() - make_interval(days => :days)
        LIMIT :batch
    )
    """
)


@dataclass(frozen=True)
class RetentionReport:
    jobs_deleted: int
    audit_rows_deleted: int


async def _delete_in_batches(
    engine: AsyncEngine, statement: TextClause, *, days: int, batch: int
) -> int:
    total = 0
    while True:
        async with engine.begin() as conn:  # one short transaction per batch
            result = await conn.execute(statement, {"days": days, "batch": batch})
            deleted = int(result.rowcount)
        total += deleted
        if deleted < batch:
            return total


async def run_retention(settings: Settings, engine: AsyncEngine) -> RetentionReport:
    jobs = await _delete_in_batches(
        engine,
        _DELETE_JOBS,
        days=settings.result_retention_days,
        batch=settings.retention_batch_size,
    )
    audit = await _delete_in_batches(
        engine,
        _DELETE_AUDIT,
        days=settings.audit_retention_days,
        batch=settings.retention_batch_size,
    )
    report = RetentionReport(jobs_deleted=jobs, audit_rows_deleted=audit)
    log.info(
        "retention_completed",
        jobs_deleted=report.jobs_deleted,
        audit_rows_deleted=report.audit_rows_deleted,
        result_retention_days=settings.result_retention_days,
        audit_retention_days=settings.audit_retention_days,
    )
    return report


async def main() -> None:
    settings = get_settings()
    configure_logging(settings)
    engine = create_engine(settings, role="retention", poolclass=NullPool)
    try:
        await run_retention(settings, engine)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
