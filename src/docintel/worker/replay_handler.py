"""Consumes the audit-replay queue: writes what a failed persistence step couldn't.

Each message is applied in one transaction and is idempotent (see persistence/replay.py), so SQS
redelivery is harmless. While the database is still down the message is rescheduled with
exponential backoff (30 s ... 15 min). With the replay queue's 20 receives that is ~4 hours of
patience before the DLQ (found in a live drill: the original 3 receives x 180 s = 9 minutes
sent the audit trail of an 11-minute outage to the DLQ).
"""

from collections.abc import Mapping
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from docintel.domain.errors import DependencyUnavailableError
from docintel.domain.messages import AuditReplay
from docintel.extraction.envelope import ResultEnvelope
from docintel.ingestion.staging import DocumentStore
from docintel.persistence.errors import database_errors_as_unavailable
from docintel.persistence.replay import apply_replay
from docintel.worker.extraction_handler import retry_delay_s
from docintel.worker.handler import RetryLaterError

log = structlog.get_logger(__name__)


class AuditReplayHandler:
    def __init__(
        self, *, session_factory: async_sessionmaker[AsyncSession], store: DocumentStore
    ) -> None:
        self._session_factory = session_factory
        self._store = store

    async def handle(self, message: Mapping[str, Any]) -> None:
        bundle = AuditReplay.model_validate_json(message["Body"])
        with structlog.contextvars.bound_contextvars(job_id=str(bundle.job_id)):
            envelope = None
            if bundle.persist_result_from_s3:
                raw = await self._store.get_result(bundle.job_id)
                envelope = ResultEnvelope.model_validate_json(raw) if raw is not None else None
                if envelope is None:
                    log.warning("replay_result_copy_missing")  # expired: audit still replays
            receive_count = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
            try:
                with database_errors_as_unavailable():
                    async with self._session_factory() as session, session.begin():
                        job_inserted = await apply_replay(session, bundle, envelope)
            except DependencyUnavailableError as exc:
                raise RetryLaterError(
                    "database unavailable", delay_s=retry_delay_s(receive_count)
                ) from exc
            log.info(
                "audit_replayed",
                job_inserted=job_inserted,
                attempts=len(bundle.attempts),
                result=envelope is not None and job_inserted,
            )
