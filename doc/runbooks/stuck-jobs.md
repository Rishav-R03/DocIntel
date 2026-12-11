# Stuck jobs

**Fired by:** a client reporting a job "stuck" in `STAGED` or `PROCESSING`; `stuck_jobs_reaped`
warnings in worker logs (each one is an incident that already self-healed: find out why).

## What the system already does

A **reaper** runs inside every worker every 5 min; a Postgres advisory lock lets exactly one
instance act per run. "Idle" = no job event for **30 min** (longer than the 15 min max retry
backoff + 3 min visibility, and far longer than the 120 s job deadline).

| Job state | Reaper action | Why |
|---|---|---|
| async `STAGED`, idle, < 20 h old | Re-enqueue, `REQUEUED` event | Message was lost (crash between commit and publish, or consumed by a bad deploy). Duplicates are harmless: the claim is compare-and-set. |
| async `STAGED`, > 20 h old | `FAILED` / `STUCK_EXPIRED` | The staged source expires after ~1 day (S3 lifecycle); it can't be processed anyway. |
| `PROCESSING` / `VALIDATING`, idle | `FAILED` / `PROCESSING_ABANDONED` | Worker was killed mid-job on every delivery (likely a document that OOMs it). Not re-enqueued: it would crash more workers. |

So the worst case is: a lost message is retried within ~35 min, and nothing stays non-terminal forever.

## Confirm

1. The job's history: `curl -N .../api/v1/jobs/{id}/stream` (SSE replays every past event first), or
   `SELECT stage, created_at, payload FROM job_events WHERE job_id = '...' ORDER BY id`.
   - Recent `RETRY_SCHEDULED`: not stuck, it's backing off (Gemini/DB trouble; see those runbooks).
2. Is the reaper running? Worker logs: `reaper_run_failed` means it errors every run (usually the
   DB). No worker tasks running means no reaper either.
3. How many? 
   ```sql
   SELECT status, count(*), min(created_at) FROM jobs
   WHERE status NOT IN ('COMPLETED', 'FAILED') GROUP BY status;
   ```

## Act

| Finding | Action |
|---|---|
| Many `REQUEUED`, worker logs fine | Look for the message loss: a deploy that deleted messages, `enqueue_failed` in api logs, SQS errors. |
| Many `PROCESSING_ABANDONED` | Worker OOM/crash loop: ECS stopped-task reasons (`OutOfMemoryError`, exit 137); check the jobs DLQ ([dlq-redrive.md](dlq-redrive.md)); raise task memory or tighten `DOCINTEL_MAX_PAGES` / `DOCINTEL_MAX_UPLOAD_BYTES`. |
| Client can't wait 30 min | They can resubmit with a new `Idempotency-Key`. Don't hand-edit job state. |
| Reaper not running | Fix workers first; the reaper catches up on its own once they run. |

## Verify

- The non-terminal count query above shows only jobs younger than ~30 min.
- The client's job is terminal; with `REQUEUED` events, it should end `COMPLETED`.
