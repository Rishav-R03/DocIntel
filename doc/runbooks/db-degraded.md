# Database degraded or unavailable

**Fired by:** `docintel-<env>-api-5xx-rate` with `/health/ready` reporting `database` down; RDS
events; `job_persist_failed` / `sync_persist_failed` / `result_persist_failed` in logs.

## What the system already does

| Path | Behaviour while Postgres is down |
|---|---|
| Sync extract | **Still succeeds.** The result is copied to S3 first, the response is returned, and the audit + result bundle goes to the audit-replay queue (`sync_persist_failed`, `audit_replay_enqueued`). `GET /api/v1/jobs/{id}` serves the S3 copy. |
| Async submit | Fails with `503 DEPENDENCY_UNAVAILABLE` (we can't promise a job we can't record). The staged object is deleted. Clients retry; with `Idempotency-Key` a retry can't create a duplicate. |
| Workers | A finished extraction is copied to S3 and its audit replayed; the message is retried with backoff (30 s … 15 min) and, on redelivery, the result is **recovered from the S3 copy** (`result_recovered_from_copy`) instead of paying for Gemini again. |
| Audit replay | Retries with backoff for up to 20 receives (~4 h), then DLQ ([dlq-redrive.md](dlq-redrive.md)). |
| Readiness | `/health/ready` 503 → ALB stops routing to the task. If every task is unready, the ALB fails open. |

Only if S3 **and** Postgres are both down is a sync result held in the response alone.

## Confirm

1. RDS console → instance status, recent events (failover, maintenance, storage full).
2. CloudWatch `AWS/RDS`: `DatabaseConnections` (pool exhaustion?), `CPUUtilization`,
   `FreeStorageSpace`, `ReadLatency`/`WriteLatency`.
3. Logs: `filter event like /persist_failed|event_listener_connection_lost/ | stats count() by event, bin(1m)`.

## Act

| Cause | Action |
|---|---|
| Multi-AZ failover / reboot | Wait (1–2 min). Pools reconnect; the SSE listener reconnects with backoff. |
| Too many connections | Each task holds ≤ 15 (pool 10 + overflow 5). Tasks × 15 must stay below `max_connections`: cap autoscaling `max_capacity` or move up an instance class. |
| Storage full | Raise `max_allocated_storage`; check that the nightly retention task is running (`retention_completed` logs). |
| Long outage (> 1 h) | Consider pausing async intake at the API gateway. Workers keep retrying safely, but jobs at their last receive are marked `FAILED` only once the DB is back. |

Do **not** purge the audit-replay queue: it holds the cost/audit records for the outage window.

## Verify it's over

- `/health/ready` 200 on all tasks; 5xx alarm OK.
- Audit-replay queue depth falls to 0 (`audit_replayed` logs); its DLQ is empty.
- Jobs that were mid-flight reach a terminal state; the reaper catches any that don't ([stuck-jobs.md](stuck-jobs.md)).
