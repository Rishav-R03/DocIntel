# Database restore (and the restore drill)

**Use when:** data was destroyed or corrupted (bad migration, bad manual `UPDATE`, application
bug). **Not** for an outage: Multi-AZ fails over by itself ([db-degraded.md](db-degraded.md)).

## Recovery points

| Source | Granularity | Kept |
|---|---|---|
| Point-in-time recovery (automated backups) | any second, up to ~5 min ago | 1 day dev, 7 staging, 14 prod (`db_backup_retention_days`) |
| `<db>-pre-migrate-<sha>` manual snapshots | the instant before each staging/prod migration | newest 5 |
| Final snapshot | at `terraform destroy` (staging/prod) | until deleted |

RDS restores always create a **new instance**; the damaged one is left as it is (useful for
forensics, and for copying out anything written after the restore point).

## Restore procedure

1. **Stop writes** so the damage doesn't spread and nothing is written to the old instance that
   the restore would miss: scale the worker to 0 and, if the API itself is writing bad data,
   put up a maintenance response at the gateway/WAF.
   `aws ecs update-service --cluster docintel-<env> --service docintel-<env>-worker --desired-count 0`
   Async submissions keep queuing in SQS (4-day retention), so nothing is lost while the workers are down.
2. **Pick the point:** just before the damage (from logs: the bad deploy's time, the migration
   task's start). For a bad migration, the matching `pre-migrate-<sha>` snapshot is exact.
3. **Restore** into a new instance with the same network settings. `scripts/rds_restore_drill.sh`
   shows the exact command (it uses `--use-latest-restorable-time`; replace with
   `--restore-time 2026-12-12T08:30:00Z`, or `restore-db-instance-from-db-snapshot`).
4. **Switch the application** to it. The app reads `DOCINTEL_DB_HOST` from the task definition,
   and Terraform owns the instance, so for a permanent switch:
   `terraform state rm module.database.aws_db_instance.this` +
   `terraform import module.database.aws_db_instance.this <new-id>` (the identifier differs, so
   then rename it in the console or accept the new name in tfvars), apply, and redeploy.
   For a fast temporary switch: register task definitions with the new host and update both services.
5. Secrets: the restored database keeps the **password it had at the restore point**. If RDS
   rotated the managed secret since, use the secret's `AWSPREVIOUS` version or reset the master
   password on the new instance with `--manage-master-user-password`.
6. Scale workers back up; they drain the queued jobs. Check the reaper's next run.
7. Anything written between the restore point and step 1 exists only in the old instance:
   decide case by case whether to copy it over (jobs and audit rows have UUID keys, so `INSERT …
   ON CONFLICT DO NOTHING` works).

## Restore drill (Phase 7 exit criterion; quarterly in staging)

```bash
DB_INSTANCE_ID=docintel-staging \
VERIFY=1 CLUSTER=docintel-staging TASK_FAMILY=docintel-staging-api \
SUBNETS=<private_subnet_ids> SECURITY_GROUP=<api_security_group_id> \
  scripts/rds_restore_drill.sh
```

It restores the latest point into `docintel-staging-drill-<timestamp>`, waits until available,
runs `SELECT count(*), max(created_at) FROM jobs` from a task inside the VPC, deletes the copy,
and prints **RPO** (seconds of data the restore point misses) and **RTO** (minutes to an available
instance). Record both in the engineering journal; RTO for the full procedure = drill RTO + the
switch in step 4 (~10 min with a prepared task definition).

Targets: RPO ≤ 5 min (implementation.md §8, rollback strategy). There is no stated RTO target
yet: the first drill establishes the baseline, and the product owner sets the target from it.
