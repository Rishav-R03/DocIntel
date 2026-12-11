# Dead-letter queue: inspect and redrive

**Fired by:** `docintel-<env>-jobs-dlq` or `docintel-<env>-audit-replay-dlq` (any message in a DLQ).

## What the DLQ means here

The DLQ is a safety net, **not** the normal failure path:

- **Jobs queue (3 receives):** the worker marks a job `FAILED` itself on the last receive, so the
  database stays the truth. A message only reaches the DLQ when the worker could **not** run the
  handler to completion: an unparseable body (poison), or the worker process was killed mid-job on
  every delivery (OOM on one document, crash loop after a bad deploy). In the second case the
  reaper fails the job as `PROCESSING_ABANDONED` within ~35 min ([stuck-jobs.md](stuck-jobs.md)).
- **Audit-replay queue (20 receives, ~4 h of backoff):** audit/result bundles written while the
  database was down. Reaching the DLQ means the database was unavailable for **hours**, or a bundle
  is genuinely invalid. **Cost and audit records are missing from Postgres until redriven.**

DLQs keep messages for 14 days. Nothing here is urgent to the minute; **redriving before the cause
is fixed just puts the messages back into the DLQ** (and, for jobs, crashes workers again).

## Inspect (without consuming)

```bash
DLQ_URL=$(aws sqs get-queue-url --queue-name docintel-<env>-jobs-dlq --query QueueUrl --output text)
aws sqs get-queue-attributes --queue-url "$DLQ_URL" --attribute-names ApproximateNumberOfMessages
# Peek: visibility-timeout 0 returns the message to the queue immediately
aws sqs receive-message --queue-url "$DLQ_URL" --max-number-of-messages 10 \
  --visibility-timeout 0 --attribute-names All --message-attribute-names All
```

Bodies contain IDs only (job ID, schema ID, request ID): never document data. Take a `job_id` or
`request_id` to Logs Insights (`filter job_id = "..."`) to find the last error.

## Decide

| Finding | Action |
|---|---|
| Body is not valid JSON / unknown shape | Poison. Keep for the bug report, then purge those messages. |
| Worker killed (OOM, `exit code 137`) on one job | Fix or cap the cause (memory, page/size limit) first. Don't redrive that job: it's `FAILED` and the client can resubmit. |
| Bad deploy crash-looped the workers | Roll back / fix, confirm workers healthy, then redrive. |
| Audit replay after a long DB outage | Confirm the DB is healthy ([db-degraded.md](db-degraded.md)), then redrive. |

## Redrive

Moves every message back to the queue it came from; the redrive-allow policy is set in Terraform.

```bash
DLQ_ARN=$(aws sqs get-queue-attributes --queue-url "$DLQ_URL" \
  --attribute-names QueueArn --query Attributes.QueueArn --output text)
aws sqs start-message-move-task --source-arn "$DLQ_ARN" --max-number-of-messages-per-second 10
aws sqs list-message-move-tasks --source-arn "$DLQ_ARN"   # status, moved count
```

Rate-limit it (above) so a large backlog doesn't spike workers, the database or Gemini spend.

**Why redrive is safe:** both handlers are idempotent. A job message for a job that is already
terminal is acked as `job_not_claimable`; audit rows are inserted with `ON CONFLICT (attempt_id) DO
NOTHING`, so replaying a bundle twice writes each row once.

**Local (moto)** has no message-move tasks: receive from the DLQ and `send-message` each body to the
source queue, then delete it from the DLQ (this is what the Phase 5 drill did).

## Verify

- DLQ depth 0, alarm back to OK.
- Audit replay: `audit_replayed` log lines; the job's `llm_call_audit` rows exist and the cost
  dashboard shows the backfilled spend.
- Jobs: the redriven jobs reach a terminal state (`COMPLETED` or `FAILED`), none left `STAGED`.
