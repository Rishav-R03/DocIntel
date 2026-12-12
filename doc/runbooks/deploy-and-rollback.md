# Deployments, rollbacks and the canary drill

**Fired by:** a failed `Deploy` workflow run; `docintel-<env>-api-5xx-burst` during a deploy; a
need to ship a fix or undo a release.

## How a release moves

```
CI green on main -> build image once (tag = git SHA) -> dev -> staging (+ smoke + e2e) -> [approve] -> prod
```

Each environment runs `scripts/deploy_ecs.sh`:

1. Register new task definitions (only the `app` image changes).
2. **staging/prod:** snapshot RDS (`<db>-pre-migrate-<sha>`; newest 5 kept).
3. Run `alembic upgrade head` as a one-off task. A failure stops here: **services untouched.**
4. **api, CANARY:** new revision starts in the idle target group, gets **10 %** of traffic for
   `canary_bake_minutes` (dev 2, staging/prod 10), then 100 %; the old revision stays up 5 more
   minutes so a rollback is instant. **worker, rolling.**
5. Smoke test waits until `/health/ready` reports the **new SHA** (a rolled-back canary still
   answers 200, but with the old version).
6. **staging only:** `scripts/e2e_check.py` (real Gemini, < $0.01).

## What rolls back automatically

| Trigger | Mechanism |
|---|---|
| New tasks fail to start or fail health checks | ECS deployment circuit breaker |
| `*-api-5xx-burst` (≥ 5 target 5xx/min, 2 of 3 min) or `*-api-5xx-rate` fires mid-deploy | ECS deployment alarms (`rollback = true`) |
| Any failure at step 3 | Script stops before touching services |

The pipeline prints the deployment's final status, the reason and which alarm fired, then fails.
**A rolled-back deploy needs no operator action to restore service**: the old revision is
already serving. The job is to find out why.

> Caveat: the 5xx alarms watch the whole load balancer, not only the canary. A Gemini outage
> that starts mid-deploy can roll back an innocent release. Check `gemini_call_failed` before
> blaming the code; if the release was fine, re-run the workflow once the provider recovers.

## Manual rollback (bad release that passed the canary)

Re-deploy the previous good SHA through the pipeline. Images are immutable and kept, so this is
a promotion, not a rebuild:

```bash
gh workflow run Deploy --ref <previous-good-sha>   # runs build (skips: image exists) -> dev -> staging -> prod
```

Faster, prod only, when the pipeline itself is the problem:

```bash
aws ecs update-service --cluster docintel-prod --service docintel-prod-api \
  --task-definition docintel-prod-api:<previous-revision>
```

**Migrations are not rolled back.** They are expand-only (implementation.md §8.2), so the
previous code runs fine on the new schema. If a migration itself destroyed data, restore from the
pre-migration snapshot ([db-restore.md](db-restore.md)).

## Canary rollback drill (Phase 7 exit criterion; run in staging)

Proves that a release whose tasks never become healthy is rolled back without a human.

1. Pick a commit, change nothing in code. In the **staging** task definition used by the drill,
   break readiness: register a revision whose `app` command is
   `["sh", "-c", "exit 1"]` (or set `DOCINTEL_DB_HOST=does-not-exist`, which makes
   `/health/ready` 503).
2. `aws ecs update-service --cluster docintel-staging --service docintel-staging-api --task-definition <broken>`.
3. Watch: `aws ecs list-service-deployments --cluster docintel-staging --service docintel-staging-api`,
   then `describe-service-deployments` on the newest. Expected: `IN_PROGRESS` → `ROLLBACK_IN_PROGRESS`
   → `ROLLBACK_SUCCESSFUL`, with the circuit breaker as the reason.
4. During the drill, `curl /health/ready` in a loop: it must stay 200 on the old version throughout
   (at most 10 % of requests ever reach the canary, and only while its tasks are registered).
5. Record: time from update to `ROLLBACK_SUCCESSFUL`, and any non-200 seen. Add to the journal.

Repeat with an **alarm-driven** rollback: deploy a revision with `DOCINTEL_GEMINI_API_KEY` set to
an invalid value, so health checks pass but sync extractions return 5xx; drive ≥ 5 sync requests a
minute at the canary (`scripts/e2e_check.py` in a loop) until `*-api-5xx-burst` fires.
