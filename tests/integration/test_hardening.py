"""Phase 6: stuck-job reaper and Idempotency-Key, against real Postgres + moto."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import aioboto3
import asyncpg
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import NullPool

from docintel.api.main import create_app
from docintel.maintenance.reaper import REAPER_LOCK_ID, reap_stuck_jobs
from docintel.messaging import JobQueue
from docintel.persistence.db import create_engine, create_session_factory
from docintel.settings import Settings
from tests.helpers import make_pdf
from tests.integration.conftest import Aws, _dsn, app_settings, fetch

pytestmark = pytest.mark.integration

STUCK_AFTER = timedelta(minutes=30)
GIVE_UP_AFTER = timedelta(hours=20)


# ----------------------------------------------------------------------------- reaper
def _staged_job(
    db: Settings, *, created_ago: timedelta, last_event_ago: timedelta, status: str = "STAGED"
) -> uuid.UUID:
    job_id = uuid.uuid4()
    now = datetime.now(UTC)
    fetch(
        db,
        "INSERT INTO jobs (id, mode, status, schema_id, request_id, mime_type, size_bytes,"
        " payload_sha256, s3_key, created_at) VALUES ($1, 'ASYNC', $3, 'invoice.v1',"
        " 'req-reaper', 'application/pdf', 1, repeat('0', 64), 'k', $2)",
        job_id,
        now - created_ago,
        status,
    )
    fetch(
        db,
        "INSERT INTO job_events (job_id, stage, created_at) VALUES ($1, 'S3_STAGED', $2)",
        job_id,
        now - last_event_ago,
    )
    return job_id


def _reap(db: Settings, aws: Aws) -> Any:
    async def go() -> Any:
        engine = create_engine(db, role="test", poolclass=NullPool)
        try:
            session = aioboto3.Session(region_name="us-east-1")
            async with session.client("sqs", endpoint_url=aws.endpoint) as sqs:
                return await reap_stuck_jobs(
                    create_session_factory(engine),
                    JobQueue(sqs, aws.queue_url),
                    stuck_after=STUCK_AFTER,
                    give_up_after=GIVE_UP_AFTER,
                )
        finally:
            await engine.dispose()

    return asyncio.run(go())


def _stages(db: Settings, job_id: uuid.UUID) -> list[str]:
    rows = fetch(db, "SELECT stage FROM job_events WHERE job_id = $1 ORDER BY id", job_id)
    return [r["stage"] for r in rows]


def test_reaper_requeues_stuck_jobs_and_leaves_backing_off_jobs_alone(
    db_settings: Settings, aws: Aws
) -> None:
    stuck = _staged_job(
        db_settings, created_ago=timedelta(hours=1), last_event_ago=timedelta(minutes=40)
    )
    backing_off = _staged_job(
        db_settings, created_ago=timedelta(hours=1), last_event_ago=timedelta(minutes=5)
    )
    expired = _staged_job(
        db_settings, created_ago=timedelta(hours=21), last_event_ago=timedelta(hours=21)
    )

    report = _reap(db_settings, aws)
    assert report.ran
    assert (report.requeued, report.expired) >= (1, 1)

    queued = [json.loads(m["Body"])["job_id"] for m in aws.messages()]
    assert str(stuck) in queued
    assert str(backing_off) not in queued  # recent RETRY/STAGED activity: not stuck
    assert _stages(db_settings, stuck)[-1] == "REQUEUED"
    assert _stages(db_settings, backing_off) == ["S3_STAGED"]
    [row] = fetch(db_settings, "SELECT status, error_code FROM jobs WHERE id = $1", expired)
    assert (row["status"], row["error_code"]) == ("FAILED", "STUCK_EXPIRED")


def test_reaper_fails_abandoned_in_flight_jobs_without_requeueing(
    db_settings: Settings, aws: Aws
) -> None:
    # Worker OOM-killed on every delivery: message in the DLQ, job frozen mid-processing.
    abandoned = _staged_job(
        db_settings,
        created_ago=timedelta(hours=1),
        last_event_ago=timedelta(minutes=45),
        status="PROCESSING",
    )
    running = _staged_job(  # a job being worked on right now must not be touched
        db_settings,
        created_ago=timedelta(hours=1),
        last_event_ago=timedelta(seconds=30),
        status="PROCESSING",
    )

    report = _reap(db_settings, aws)
    assert report.abandoned >= 1

    [row] = fetch(db_settings, "SELECT status, error_code FROM jobs WHERE id = $1", abandoned)
    assert (row["status"], row["error_code"]) == ("FAILED", "PROCESSING_ABANDONED")
    assert _stages(db_settings, abandoned)[-1] == "FAILED"
    [row] = fetch(db_settings, "SELECT status FROM jobs WHERE id = $1", running)
    assert row["status"] == "PROCESSING"
    queued = [json.loads(m["Body"])["job_id"] for m in aws.messages()]
    assert str(abandoned) not in queued  # a poison document must not crash more workers


def test_only_one_reaper_runs_at_a_time(db_settings: Settings, aws: Aws) -> None:
    async def hold_lock_and_reap() -> Any:
        conn = await asyncpg.connect(
            _dsn(
                db_settings.db_host,
                db_settings.db_user,
                db_settings.db_password.get_secret_value(),
                db_settings.db_name,
            )
        )
        try:
            async with conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", REAPER_LOCK_ID)
                return await asyncio.to_thread(_reap, db_settings, aws)  # another "instance"
        finally:
            await conn.close()

    assert asyncio.run(hold_lock_and_reap()).ran is False


# ----------------------------------------------------------------------------- Idempotency-Key
def _post(
    client: TestClient,
    content: bytes,
    *,
    key: str | None,
    client_id: str | None = "acme",
    mode: str = "async",
) -> Any:
    headers = {}
    if key is not None:
        headers["Idempotency-Key"] = key
    if client_id is not None:
        headers["X-Client-Id"] = client_id
    return client.post(
        f"/api/v1/extract?mode={mode}",
        files={"file": ("inv.pdf", content, "application/pdf")},
        data={"schema_id": "invoice.v1"},
        headers=headers,
    )


@pytest.mark.parametrize("client_id", ["acme", None], ids=["with-client-id", "anonymous"])
def test_same_key_returns_the_original_job_once(
    db_settings: Settings, aws: Aws, client_id: str | None
) -> None:
    pdf = make_pdf(1)
    key = f"key-{uuid.uuid4().hex[:8]}"
    with TestClient(create_app(app_settings(db_settings, aws))) as client:
        first = _post(client, pdf, key=key, client_id=client_id)
        second = _post(client, pdf, key=key, client_id=client_id)
    assert first.status_code == second.status_code == 202
    assert first.json()["job_id"] == second.json()["job_id"]
    assert "idempotent-replayed" not in first.headers
    assert second.headers["idempotent-replayed"] == "true"
    assert len(aws.messages()) == 1  # queued (and paid for) once
    assert len(aws.objects()) == 1


def test_same_key_with_a_different_document_is_409(db_settings: Settings, aws: Aws) -> None:
    with TestClient(create_app(app_settings(db_settings, aws))) as client:
        assert _post(client, make_pdf(1), key="key-reuse").status_code == 202
        res = _post(client, make_pdf(2), key="key-reuse")
    assert res.status_code == 409
    assert res.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_key_is_rejected_for_sync_and_when_malformed(db_settings: Settings, aws: Aws) -> None:
    with TestClient(create_app(app_settings(db_settings, aws))) as client:
        assert _post(client, make_pdf(1), key="k1", mode="sync").status_code == 400
        assert _post(client, make_pdf(1), key="bad key!").status_code == 400


def test_concurrent_duplicate_loses_the_race_cleanly(db_settings: Settings, aws: Aws) -> None:
    """Force the race: the second request's lookup misses, its insert hits the unique constraint,
    and it must return the winner's job and remove its own staged copy."""
    pdf = make_pdf(1)
    with TestClient(create_app(app_settings(db_settings, aws))) as client:
        winner = _post(client, pdf, key="key-race")
        service = client.app.state.resources.ingestion  # type: ignore[attr-defined]
        real_find = service._find_by_key
        calls = {"n": 0}

        async def miss_once(client_id: str | None, key: str) -> Any:
            calls["n"] += 1
            return None if calls["n"] == 1 else await real_find(client_id, key)

        service._find_by_key = miss_once
        loser = _post(client, pdf, key="key-race")
    assert loser.status_code == 202
    assert loser.json()["job_id"] == winner.json()["job_id"]
    assert loser.headers["idempotent-replayed"] == "true"
    assert len(aws.objects()) == 1  # the loser's staged object was cleaned up
    assert len(aws.messages()) == 1
