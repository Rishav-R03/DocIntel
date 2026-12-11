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
  Workers **pause SQS intake** (`worker_paused` log line), so async jobs wait in the queue rather
  than burning their 3 receives; nothing is lost. `/health/ready` reports `gemini` down. ALB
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

## Verify it's over

- `circuit_state_changed ... new=CLOSED` for every model; `CircuitOpen` alarm back to OK.
- `/health/ready` → 200; `worker_paused` stops appearing.
- Queue `ApproximateNumberOfMessagesVisible` on `docintel-<env>-jobs` trends to 0 as workers catch up.
- Spot-check that jobs submitted during the outage are `COMPLETED`, not `FAILED`.
