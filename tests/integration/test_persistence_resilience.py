"""Phase 5: nothing is lost when Postgres is down, and nothing is paid for twice.

Real Postgres + moto (S3, SQS); Gemini scripted.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import aioboto3
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from docintel.api.main import create_app
from docintel.ingestion.staging import DocumentStore, result_key
from docintel.maintenance.retention import run_retention
from docintel.messaging import AuditReplayQueue
from docintel.persistence.db import create_engine, create_session_factory
from docintel.settings import Settings
from docintel.worker.extraction_handler import ExtractionHandler
from docintel.worker.handler import RetryLaterError
from docintel.worker.replay_handler import AuditReplayHandler
from tests.fakes import ScriptedGemini, invoice_payload, pipeline_with, response
from tests.helpers import make_pdf
from tests.integration.conftest import Aws, app_settings, fetch
from tests.integration.test_sync_api import _app, _sync

pytestmark = pytest.mark.integration


def _count(db: Settings, sql: str, *args: Any) -> int:
    return len(fetch(db, sql, *args))


def _replay(db_settings: Settings, aws: Aws, message: dict[str, Any]) -> None:
    async def go() -> None:
        engine = create_engine(db_settings, role="test", poolclass=NullPool)
        try:
            session = aioboto3.Session(region_name="us-east-1")
            async with session.client("s3", endpoint_url=aws.endpoint) as s3:
                handler = AuditReplayHandler(
                    session_factory=create_session_factory(engine),
                    store=DocumentStore(s3, bucket=aws.bucket, kms_key_id=None),
                )
                await handler.handle(message)
        finally:
            await engine.dispose()

    asyncio.run(go())


# ----------------------------------------------------------------------------- sync, DB down
def test_db_outage_during_sync_is_fully_recovered_by_replay(
    db_settings: Settings, aws: Aws
) -> None:
    down = app_settings(db_settings, aws, db_port=1, db_connect_timeout_s=1)
    with TestClient(_app(down, pipeline_with(ScriptedGemini(response(invoice_payload()))))) as c:
        res = _sync(c, request_id="req-p5-outage")
    assert res.status_code == 200  # NFR-05: the client still gets its result
    job_id = uuid.UUID(res.json()["job_id"])

    # The result survived in S3; the audit bundle is in the replay queue (no result data in it).
    envelope = json.loads(
        aws.s3.get_object(Bucket=aws.bucket, Key=result_key(job_id))["Body"].read()
    )
    assert envelope["data"]["invoice_number"]["value"] == "INV-2041"
    assert envelope["client_id"] == "acme"
    [message] = aws.messages(aws.replay_queue_url)
    bundle = json.loads(message["Body"])
    assert bundle["type"] == "audit.replay"
    assert bundle["persist_result_from_s3"] is True
    assert "data" not in json.dumps(bundle["job"])
    assert [e["stage"] for e in bundle["events"]] == [
        "UPLOADED",
        "S3_STAGED",
        "GEMINI_PROCESSING",
        "VALIDATED",
        "COMPLETED",
    ]
    assert _count(db_settings, "SELECT 1 FROM jobs WHERE id = $1", job_id) == 0

    # Database back: replay writes everything...
    _replay(db_settings, aws, message)
    [job] = fetch(db_settings, "SELECT status, mode FROM jobs WHERE id = $1", job_id)
    assert (job["status"], job["mode"]) == ("COMPLETED", "SYNC")
    assert _count(db_settings, "SELECT 1 FROM job_events WHERE job_id = $1", job_id) == 5
    assert _count(db_settings, "SELECT 1 FROM extraction_results WHERE job_id = $1", job_id) == 1
    [audit] = fetch(db_settings, "SELECT * FROM llm_call_audit WHERE job_id = $1", job_id)
    assert str(audit["attempt_id"]) == bundle["attempts"][0]["attempt_id"]
    assert str(audit["estimated_cost_usd"]) == "0.005250"

    # ...and a duplicate delivery (SQS is at-least-once) changes nothing.
    _replay(db_settings, aws, message)
    assert _count(db_settings, "SELECT 1 FROM job_events WHERE job_id = $1", job_id) == 5
    assert _count(db_settings, "SELECT 1 FROM llm_call_audit WHERE job_id = $1", job_id) == 1


def test_get_job_is_served_from_result_copy_while_db_is_down(
    db_settings: Settings, aws: Aws
) -> None:
    down = app_settings(db_settings, aws, db_port=1, db_connect_timeout_s=1)
    with TestClient(_app(down, pipeline_with(ScriptedGemini(response(invoice_payload()))))) as c:
        job_id = _sync(c, request_id="req-p5-get").json()["job_id"]
        res = c.get(f"/api/v1/jobs/{job_id}", headers={"X-Client-Id": "acme"})
        assert res.status_code == 200
        assert res.headers["x-served-from"] == "result-copy"
        body = res.json()
        assert body["status"] == "COMPLETED"
        assert body["attempt_count"] is None
        assert body["result"]["data"]["total_amount"]["value"] == "1180.00"
        # Same visibility rule as the database path: another client gets the 503, not the data.
        other = c.get(f"/api/v1/jobs/{job_id}", headers={"X-Client-Id": "someone-else"})
        assert other.status_code == 503
        # Unknown job while the database is down: still an honest 503.
        assert c.get(f"/api/v1/jobs/{uuid.uuid4()}").status_code == 503


# ----------------------------------------------------------------------------- worker, DB blip
def test_worker_persist_failure_does_not_pay_for_the_model_twice(
    db_settings: Settings, aws: Aws
) -> None:
    settings = app_settings(db_settings, aws)
    with TestClient(create_app(settings)) as client:
        job_id = uuid.UUID(
            client.post(
                "/api/v1/extract",
                files={"file": ("inv.pdf", make_pdf(1), "application/pdf")},
                data={"schema_id": "invoice.v1"},
            ).json()["job_id"]
        )
    [job_message] = aws.messages()

    async def run(gemini: ScriptedGemini, *, receive_count: int, fail_persist: bool) -> None:
        engine = create_engine(settings, role="test", poolclass=NullPool)
        real_factory = create_session_factory(engine)
        calls = {"n": 0}

        def factory() -> Any:
            calls["n"] += 1
            if fail_persist and calls["n"] == 2:  # 1st: claim succeeds; 2nd: persist fails
                raise OperationalError("SELECT 1", {}, ConnectionRefusedError("db down"))
            return real_factory()

        try:
            session = aioboto3.Session(region_name="us-east-1")
            async with (
                session.client("s3", endpoint_url=aws.endpoint) as s3,
                session.client("sqs", endpoint_url=aws.endpoint) as sqs,
            ):
                handler = ExtractionHandler(
                    settings=settings,
                    session_factory=factory,  # type: ignore[arg-type]
                    store=DocumentStore(s3, bucket=aws.bucket, kms_key_id=None),
                    pipeline=pipeline_with(gemini),
                    replay=AuditReplayQueue(sqs, aws.replay_queue_url),
                )
                await handler.handle(
                    {**job_message, "Attributes": {"ApproximateReceiveCount": str(receive_count)}}
                )
        finally:
            await engine.dispose()

    first = ScriptedGemini(response(invoice_payload()))
    with pytest.raises(RetryLaterError):
        asyncio.run(run(first, receive_count=1, fail_persist=True))
    assert len(first.calls) == 1
    assert aws.s3.head_object(Bucket=aws.bucket, Key=result_key(job_id))  # result copy saved

    second = ScriptedGemini()  # raises if called: the model must NOT be called again
    asyncio.run(run(second, receive_count=2, fail_persist=False))
    assert second.calls == []
    [job] = fetch(db_settings, "SELECT status FROM jobs WHERE id = $1", job_id)
    assert job["status"] == "COMPLETED"
    assert _count(db_settings, "SELECT 1 FROM extraction_results WHERE job_id = $1", job_id) == 1

    # The first run's attempt reaches the audit table through the replay queue, exactly once.
    [replay_message] = aws.messages(aws.replay_queue_url)
    _replay(db_settings, aws, replay_message)
    _replay(db_settings, aws, replay_message)
    assert _count(db_settings, "SELECT 1 FROM llm_call_audit WHERE job_id = $1", job_id) == 1


# ----------------------------------------------------------------------------- retention
def test_retention_deletes_only_old_terminal_jobs_and_old_audit(db_settings: Settings) -> None:
    old = datetime.now(UTC) - timedelta(days=100)
    ids = {name: uuid.uuid4() for name in ("old_done", "old_failed", "old_inflight", "recent")}
    rows = [
        (ids["old_done"], "COMPLETED", old),
        (ids["old_failed"], "FAILED", old),
        (ids["old_inflight"], "STAGED", old),
        (ids["recent"], "COMPLETED", datetime.now(UTC)),
    ]
    for job_id, status, created in rows:
        fetch(
            db_settings,
            "INSERT INTO jobs (id, mode, status, schema_id, request_id, mime_type, size_bytes,"
            " payload_sha256, s3_key, created_at) VALUES ($1, 'ASYNC', $2, 'invoice.v1', 'r',"
            " 'application/pdf', 1, repeat('0', 64), 'k', $3)",
            job_id,
            status,
            created,
        )
        fetch(db_settings, "INSERT INTO job_events (job_id, stage) VALUES ($1, 'UPLOADED')", job_id)
    audit_old, audit_new = uuid.uuid4(), uuid.uuid4()
    for job_id, created in (
        (audit_old, datetime.now(UTC) - timedelta(days=400)),
        (audit_new, datetime.now(UTC)),
    ):
        fetch(
            db_settings,
            "INSERT INTO llm_call_audit (job_id, attempt, model, prompt_version, input_mode,"
            " latency_ms, outcome, created_at)"
            " VALUES ($1, 1, 'm', 'v', 'INLINE', 1, 'SUCCESS', $2)",
            job_id,
            created,
        )

    async def go() -> Any:
        engine = create_engine(db_settings, role="test", poolclass=NullPool)
        try:
            return await run_retention(
                db_settings.model_copy(update={"retention_batch_size": 1}), engine
            )
        finally:
            await engine.dispose()

    asyncio.run(go())  # batch size 1: exercises the batching loop
    remaining = {
        r["id"]
        for r in fetch(db_settings, "SELECT id FROM jobs WHERE id = ANY($1)", list(ids.values()))
    }
    assert remaining == {ids["old_inflight"], ids["recent"]}  # never deletes in-flight work
    assert (
        _count(db_settings, "SELECT 1 FROM job_events WHERE job_id = $1", ids["old_done"]) == 0
    )  # cascade
    audit_left = {
        r["job_id"]
        for r in fetch(
            db_settings,
            "SELECT job_id FROM llm_call_audit WHERE job_id = ANY($1)",
            [audit_old, audit_new],
        )
    }
    assert audit_left == {audit_new}


def test_replay_backs_off_while_database_is_still_down(db_settings: Settings, aws: Aws) -> None:
    """Regression from the live drill: a long outage must reschedule with growing delays, not burn
    receives every 180 s and land in the DLQ after 9 minutes."""
    from docintel.domain.messages import AttemptRecord, AuditReplay

    attempt = AttemptRecord(
        attempt_id=uuid.uuid4(),
        attempt=1,
        model="m",
        prompt_version="v",
        input_mode="INLINE",
        latency_ms=1,
        outcome="SUCCESS",
        at=datetime.now(UTC),
    )  # non-empty: an empty bundle issues no SQL, so it would never touch the database
    message = {"Body": AuditReplay(job_id=uuid.uuid4(), attempts=[attempt]).model_dump_json()}
    down = db_settings.model_copy(update={"db_port": 1, "db_connect_timeout_s": 1})
    delays = []
    for receive_count in (1, 3, 8):
        with pytest.raises(RetryLaterError) as retry:
            _replay(
                down,
                aws,
                {**message, "Attributes": {"ApproximateReceiveCount": str(receive_count)}},
            )
        delays.append(retry.value.delay_s)
    assert delays == [30, 120, 900]  # capped at 15 min: 20 receives ~= 4 h before the DLQ
