#!/usr/bin/env bash
# Deploy IMAGE to one environment:
#   1. register new task-definition revisions (only the `app` container's image changes; sidecars
#      such as the OTel collector are kept as Terraform defined them);
#   2. if DB_INSTANCE_ID is set (staging/prod): snapshot RDS, so a bad migration is a restore, not
#      a rebuild; keep the newest KEEP_SNAPSHOTS pre-migration snapshots;
#   3. run migrations as a one-off task on the NEW revision;
#   4. roll out api (CANARY: 10 % -> bake -> 100 %, alarm-guarded) and worker (rolling), and wait
#      for each ECS service deployment to reach a terminal state. A rollback fails the job.
#
# Migrations run *before* the rollout, so they must stay backward compatible with the currently
# running code for one release (expand/contract, implementation.md §8.2).
set -euo pipefail

: "${IMAGE:?}" "${CLUSTER:?}" "${API_SERVICE:?}" "${WORKER_SERVICE:?}"
: "${API_TASK_FAMILY:?}" "${WORKER_TASK_FAMILY:?}" "${SUBNETS:?}" "${SECURITY_GROUP:?}"
DB_INSTANCE_ID=${DB_INSTANCE_ID:-}
GIT_SHA=${GIT_SHA:-${IMAGE##*:}}
KEEP_SNAPSHOTS=${KEEP_SNAPSHOTS:-5}
DEPLOY_TIMEOUT_S=${DEPLOY_TIMEOUT_S:-2400} # canary bake 10 min + final bake 5 min + margin

CONTAINER=app

register_revision() {
  local family=$1
  aws ecs describe-task-definition --task-definition "$family" --query taskDefinition --output json \
    | jq --arg image "$IMAGE" --arg name "$CONTAINER" '
        .containerDefinitions |= map(if .name == $name then .image = $image else . end)
        | del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities,
              .registeredAt, .registeredBy, .deregisteredAt)' \
    > "/tmp/${family}.json"
  aws ecs register-task-definition --cli-input-json "file:///tmp/${family}.json" \
    --query taskDefinition.taskDefinitionArn --output text
}

snapshot_database() {
  local id="${DB_INSTANCE_ID}-pre-migrate-${GIT_SHA:0:12}"
  if aws rds describe-db-snapshots --db-snapshot-identifier "$id" >/dev/null 2>&1; then
    echo "snapshot $id already exists (redeploy of the same commit)"
  else
    aws rds create-db-snapshot --db-instance-identifier "$DB_INSTANCE_ID" \
      --db-snapshot-identifier "$id" --tags "Key=purpose,Value=pre-migration" "Key=git_sha,Value=$GIT_SHA" >/dev/null
    echo "waiting for snapshot $id"
    aws rds wait db-snapshot-available --db-snapshot-identifier "$id"
  fi
  # Prune: newest KEEP_SNAPSHOTS pre-migration snapshots stay (PITR covers everything else).
  aws rds describe-db-snapshots --db-instance-identifier "$DB_INSTANCE_ID" --snapshot-type manual \
    --query "reverse(sort_by(DBSnapshots[?starts_with(DBSnapshotIdentifier, '${DB_INSTANCE_ID}-pre-migrate-')], &SnapshotCreateTime))[${KEEP_SNAPSHOTS}:].DBSnapshotIdentifier" \
    --output text | tr '\t' '\n' | while read -r old; do
      [[ -n "$old" && "$old" != "None" ]] || continue
      echo "pruning old snapshot $old"
      aws rds delete-db-snapshot --db-snapshot-identifier "$old" >/dev/null
    done
}

# Wait for the service deployment created after $2 (epoch seconds) to finish.
wait_for_deployment() {
  local service=$1 started=$2 deadline=$(( $(date +%s) + DEPLOY_TIMEOUT_S )) arn="" status="" last=""
  while (( $(date +%s) < deadline )); do
    if [[ -z "$arn" ]]; then
      arn=$(aws ecs list-service-deployments --cluster "$CLUSTER" --service "$service" \
        --created-at "after=${started}" --query 'serviceDeployments[0].serviceDeploymentArn' --output text)
      [[ "$arn" == "None" ]] && arn=""
    fi
    if [[ -n "$arn" ]]; then
      status=$(aws ecs describe-service-deployments --service-deployment-arns "$arn" \
        --query 'serviceDeployments[0].status' --output text)
      [[ "$status" != "$last" ]] && echo "$service: $status" && last=$status
      case "$status" in
        SUCCESSFUL) return 0 ;;
        ROLLBACK_SUCCESSFUL | ROLLBACK_FAILED | STOPPED)
          aws ecs describe-service-deployments --service-deployment-arns "$arn" \
            --query 'serviceDeployments[0].{status:status,reason:statusReason,alarms:alarms,breaker:deploymentCircuitBreaker}' \
            --output json
          echo "::error::$service deployment ended in $status: the previous revision is serving"
          return 1 ;;
      esac
    fi
    sleep 15
  done
  echo "::error::$service deployment did not finish within ${DEPLOY_TIMEOUT_S}s (last status: ${status:-unknown})"
  return 1
}

echo "::group::Register task definitions"
api_td=$(register_revision "$API_TASK_FAMILY")
worker_td=$(register_revision "$WORKER_TASK_FAMILY")
echo "api=$api_td"
echo "worker=$worker_td"
echo "::endgroup::"

if [[ -n "$DB_INSTANCE_ID" ]]; then
  echo "::group::Snapshot database before migrations"
  snapshot_database
  echo "::endgroup::"
fi

echo "::group::Run database migrations"
task_arn=$(aws ecs run-task \
  --cluster "$CLUSTER" \
  --task-definition "$api_td" \
  --launch-type FARGATE \
  --network-configuration "awsvpcConfiguration={subnets=[${SUBNETS}],securityGroups=[${SECURITY_GROUP}],assignPublicIp=DISABLED}" \
  --overrides "{\"containerOverrides\":[{\"name\":\"${CONTAINER}\",\"command\":[\"alembic\",\"upgrade\",\"head\"]}]}" \
  --started-by "deploy-migrate" \
  --query 'tasks[0].taskArn' --output text)
echo "migration task: $task_arn"
aws ecs wait tasks-stopped --cluster "$CLUSTER" --tasks "$task_arn"
exit_code=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task_arn" \
  --query "tasks[0].containers[?name=='${CONTAINER}'].exitCode | [0]" --output text)
if [[ "$exit_code" != "0" ]]; then
  reason=$(aws ecs describe-tasks --cluster "$CLUSTER" --tasks "$task_arn" \
    --query 'tasks[0].stoppedReason' --output text)
  echo "::error::migration failed (exit=$exit_code, reason=$reason); services NOT updated"
  exit 1
fi
echo "::endgroup::"

echo "::group::Roll out services"
started=$(date +%s)
aws ecs update-service --cluster "$CLUSTER" --service "$API_SERVICE" --task-definition "$api_td" >/dev/null
aws ecs update-service --cluster "$CLUSTER" --service "$WORKER_SERVICE" --task-definition "$worker_td" >/dev/null
# Both deployments run concurrently; wait for each. The worker usually finishes first.
failed=0
wait_for_deployment "$WORKER_SERVICE" "$started" || failed=1
wait_for_deployment "$API_SERVICE" "$started" || failed=1
echo "::endgroup::"
if (( failed )); then exit 1; fi
echo "deployed $IMAGE"
