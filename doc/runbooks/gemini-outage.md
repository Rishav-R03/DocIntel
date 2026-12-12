# Gemini outage or throttling

**Fired by:** `docintel-<env>-model-circuit-open` (a breaker kept opening for 3 of 5 minutes), often
together with `docintel-<env>-api-5xx-rate` (sync requests returning 502/503/504).

## What the system already does

- **Per-model circuit breaker** (in every api and worker process): opens after 5 consecutive
  retryable failures, or ≥ 50 % failures over ≥ 10 calls in 30 s. While open (30 s), calls to that
  model fail instantly instead of waiting on timeouts; then 3 probe calls decide whether to close.
- **Failover:** if the primary (`gemini-3.8-flash`) is open, requests go straight to the fallback
  (`gemini-3.5-flash-lite`). Results are still schema-valid, typically with lower confidence.
- **All models open:** sync requests fail fast with `503 UPSTREAM_UNAVAILABLE` and `Retry-After`.
  Workers **pause SQS intake** (`worker_paused` log line) while every breaker is open.
- **Async jobs survive long outages:** a job that fails with `UPSTREAM_UNAVAILABLE` goes back to
  `STAGED` and is re-published as a fresh message delayed 30 s, 60 s, 120 s … up to 15 min
  (`provider_unavailable_requeued` log line). This does not spend SQS receives, so a job keeps
  retrying for `DOCINTEL_UPSTREAM_RETRY_WINDOW_S` (6 h) of age before it can fail. Expect
  completions to lag the end of the outage by up to one backoff step.
  (Before Phase 8 a job had only 3 receives, about 95 s: the outage drill showed that any longer
  outage failed every queued job.) `/health/ready` reports `gemini` down. ALB
  health checks use readiness, but every task sees the same outage, so they all stay in
  rotation: the ALB fails open when all targets are unhealthy.

**Do not** restart tasks to "fix" this: a restart resets the breakers to CLOSED and sends a burst
of traffic at a provider that is already failing.

## Confirm

1. Which model? Dashboard `docintel-<env>-cost` → "Model calls by outcome"; or Logs Insights on
   both log groups:
   ```
   filter event = "circuit_state_changed" | stats count() by circuit, new | sort count desc
   ```
2. What error? `filter event = "gemini_call_failed" | stats count() by model, error_type, http_status`
   - `429` / `RESOURCE_EXHAUSTED`: **our quota**, not their outage (see below).
   - `500` / `503` / timeouts: provider side. Check the Google AI / Vertex status page.
   - `401` / `403`: key revoked or rotated wrong. The breaker does **not** open for these (they are
     not retryable); they show up as 5xx with `EXTRACTION_FAILED`. Fix the secret (below).

## Act

| Situation | Action |
|---|---|
| Primary open, fallback serving | Nothing urgent. Announce degraded accuracy if it lasts > 30 min. |
| All open, provider incident | Post status: sync unavailable, async delayed but safe. Wait. |
| 429 on our project | Raise quota / billing tier in Google Cloud console; lower `DOCINTEL_WORKER_CONCURRENCY` to shed load. |
| Key invalid | `aws secretsmanager put-secret-value --secret-id docintel-<env>/gemini-api-key --secret-string file://key.txt` (no key in shell history), then `aws ecs update-service --force-new-deployment` for api and worker. |
| Primary degraded for hours | Temporarily swap models: set `DOCINTEL_GEMINI_MODEL` to the fallback via a new task definition revision. Revert after. |
| Outage longer than 6 h | Jobs older than the window start failing with `UPSTREAM_UNAVAILABLE` on their last receive. Raise `DOCINTEL_UPSTREAM_RETRY_WINDOW_S` (must stay below the reaper's 20 h give-up) or tell clients to resubmit afterwards. |

## Drill (local, no provider cost)

```bash
DOCINTEL_GEMINI_STUB=true DOCINTEL_GEMINI_STUB_OUTAGE_S=240 \
  docker compose up -d --build --force-recreate api worker
docker compose run --rm --no-deps -e BASE_URL=http://api:8000 test python scripts/outage_drill.py
```

This checks fast-failing sync 503s, readiness reporting, and that async jobs submitted during
the outage all complete with no restart. Last run (2026-12-12): passed. A 240 s outage gave 20
requeues, and all jobs completed about 170 s after recovery.

## Verify it's over

- `circuit_state_changed ... new=CLOSED` for every model; `CircuitOpen` alarm back to OK.
- `/health/ready` → 200; `worker_paused` stops appearing.
- Queue `ApproximateNumberOfMessagesVisible` on `docintel-<env>-jobs` trends to 0 as workers catch up.
- Spot-check that jobs submitted during the outage are `COMPLETED`, not `FAILED`.
