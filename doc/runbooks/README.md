# Runbooks

One page per alarm or failure mode. Every CloudWatch alarm's description names its runbook here.
Each page follows the same shape: **what fired → what the system already does on its own → how to
confirm → what to do → how to verify it's over.** The step that matters most is the second one: most
incidents here are already being handled automatically, and the main risk is an operator undoing that.

| Runbook | Fired by | First question to answer |
|---|---|---|
| [gemini-outage.md](gemini-outage.md) | `*-model-circuit-open`, `*-api-5xx-rate` | Is it one model or all models? |
| [dlq-redrive.md](dlq-redrive.md) | `*-jobs-dlq`, `*-audit-replay-dlq` | Is the cause fixed? Never redrive before that. |
| [db-degraded.md](db-degraded.md) | `*-api-5xx-rate`, readiness `database` check | Is RDS down, or just slow / out of connections? |
| [stuck-jobs.md](stuck-jobs.md) | Customer report, `stuck_jobs_reaped` logs | Is the reaper running? |
| [cost-spike.md](cost-spike.md) | `*-daily-model-spend`, AWS Budget alerts | Is it volume, retries or price? |
| [deploy-and-rollback.md](deploy-and-rollback.md) | Failed `Deploy` run, `*-api-5xx-burst` | Did ECS already roll back? (usually yes) |
| [db-restore.md](db-restore.md) | Data destroyed or corrupted | Have writes been stopped? |

## Shared reference (dev environment; replace `dev` for others)

| Thing | Name |
|---|---|
| Cluster / services | `docintel-dev`, `docintel-dev-api`, `docintel-dev-worker` |
| Log groups | `/ecs/docintel-dev-api`, `/ecs/docintel-dev-worker` (JSON, one event per line) |
| Queues | `docintel-dev-jobs` (+`-dlq`), `docintel-dev-audit-replay` (+`-dlq`) |
| Metrics | Namespace `DocIntel`: `ModelCalls`, `ModelLatency`, `CostUSD`, `*Tokens`, `CircuitOpen` |
| Dashboard | `docintel-dev-cost` |
| Health | `GET /health/live` (process), `GET /health/ready` (database, s3, gemini breaker) |

Every log line carries `request_id`, and worker lines carry `job_id`: start any investigation from
one of those. With tracing on (staging: every request, prod: 10 %), lines inside a sampled request
also carry `xray_trace_id`: paste it into the X-Ray / CloudWatch trace view to see the whole path
(API → SQS → worker → each Gemini attempt → SQL) with timings. Logs Insights template:

```
fields @timestamp, event, level, request_id, job_id, error_code
| filter level in ["warning", "error"]
| sort @timestamp desc | limit 200
```

**Before any manual database change:** take note of the job IDs and the exact statement in the
incident channel. Job state transitions are compare-and-set in code; a manual `UPDATE` bypasses that
and can race with a live worker.
