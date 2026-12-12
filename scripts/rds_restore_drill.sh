#!/usr/bin/env bash
# RDS point-in-time restore drill (staging first; implementation.md 7.6). Restores the latest
# restorable state of DB_INSTANCE_ID into a NEW, throwaway instance, measures how long recovery
# takes (RTO) and how much data the restore point misses (RPO), optionally proves the copy is
# usable by running a query from inside the VPC, then deletes the copy.
#
# The source database is never modified. Run by an operator with RDS + ECS permissions:
#
#   DB_INSTANCE_ID=docintel-staging scripts/rds_restore_drill.sh
#   # optional: VERIFY=1 CLUSTER=... TASK_FAMILY=... SUBNETS=... SECURITY_GROUP=...  (query check)
#   # optional: KEEP=1 (leave the restored instance for inspection; delete it yourself)
set -euo pipefail

: "${DB_INSTANCE_ID:?}"
VERIFY=${VERIFY:-0}
KEEP=${KEEP:-0}
target="${DB_INSTANCE_ID}-drill-$(date -u +%Y%m%d%H%M)"

source_json=$(aws rds describe-db-instances --db-instance-identifier "$DB_INSTANCE_ID" --query 'DBInstances[0]' --output json)
subnet_group=$(jq -r .DBSubnetGroup.DBSubnetGroupName <<<"$source_json")
param_group=$(jq -r '.DBParameterGroups[0].DBParameterGroupName' <<<"$source_json")
security_groups=$(jq -r '[.VpcSecurityGroups[].VpcSecurityGroupId] | join(" ")' <<<"$source_json")
instance_class=$(jq -r .DBInstanceClass <<<"$source_json")
latest=$(jq -r .LatestRestorableTime <<<"$source_json")

started=$(date -u +%s)
echo "restoring $DB_INSTANCE_ID @ latest restorable time $latest -> $target"
# shellcheck disable=SC2086  # security_groups is a deliberate word list
aws rds restore-db-instance-to-point-in-time \
  --source-db-instance-identifier "$DB_INSTANCE_ID" \
  --target-db-instance-identifier "$target" \
  --use-latest-restorable-time \
  --db-instance-class "$instance_class" \
  --db-subnet-group-name "$subnet_group" \
  --vpc-security-group-ids $security_groups \
  --db-parameter-group-name "$param_group" \
  --no-multi-az --no-publicly-accessible --no-deletion-protection \
  --tags Key=purpose,Value=restore-drill >/dev/null

# The CLI waiter gives up after 30 min; large restores can take longer, so loop it.
until aws rds wait db-instance-available --db-instance-identifier "$target" 2>/dev/null; do
  echo "still restoring ($(( ($(date -u +%s) - started) / 60 )) min)"
done
available=$(date -u +%s)
endpoint=$(aws rds describe-db-instances --db-instance-identifier "$target" \
  --query 'DBInstances[0].Endpoint.Address' --output text)
rto_s=$(( available - started ))
rpo_s=$(( started - $(date -u -d "$latest" +%s) ))
echo "available: $endpoint"

verified="skipped"
if [[ "$VERIFY" == "1" ]]; then
  : "${CLUSTER:?}" "${TASK_FAMILY:?}" "${SUBNETS:?}" "${SECURITY_GROUP:?}"
  # Same image + DB credentials as the api, pointed at the copy. If the master password rotated
  # after the restore point, the copy still has the OLD one: retry with the secret's AWSPREVIOUS.
  overrides=$(jq -nc --arg host "$endpoint" '{containerOverrides: [{
    name: "app",
    environment: [{name: "DOCINTEL_DB_HOST", value: $host}],
    command: ["python", "-c", "import asyncio; from sqlalchemy import text; from docintel.settings import get_settings; from docintel.persistence.db import create_engine\nasync def main():\n    engine = create_engine(get_settings(), role=\"drill\")\n    async with engine.connect() as c:\n        print(\"jobs:\", (await c.execute(text(\"SELECT count(*) FROM jobs\"))).scalar_one())\n        print(\"latest job:\", (await c.execute(text(\"SELECT max(created_at) FROM jobs\"))).scalar_one())\n    await engine.dispose()\nasyncio.run(main())"]
  }]}')
  task=$(aws ecs run-task --cluster "$CLUSTER" --task-definition "$TASK_FAMILY" --launch-type FARGATE \
    --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${SECURITY_GROUP}],assignPublicIp=DISABLED}" \
    --overrides "$overrides" --started-by restore-drill --query 'tasks[0].taskArn' --output text)
  aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$task"
  code=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task" \
    --query "tasks[0].containers[?name=='app'].exitCode | [0]" --output text)
  verified=$([[ "$code" == "0" ]] && echo "query OK (see the task's logs)" || echo "FAILED (exit $code)")
fi

if [[ "$KEEP" != "1" ]]; then
  aws rds delete-db-instance --db-instance-identifier "$target" --skip-final-snapshot \
    --delete-automated-backups >/dev/null
  echo "deleting $target"
fi

cat <<EOF
--- restore drill $(date -u +%Y-%m-%dT%H:%MZ) ---
source        $DB_INSTANCE_ID ($instance_class)
restore point $latest
RPO           ${rpo_s}s behind the start of the drill
RTO           $(( rto_s / 60 ))m $(( rto_s % 60 ))s to an available instance (+ DNS/config switch, see runbook)
verification  $verified
EOF
[[ "$verified" != FAILED* ]]
