# These values become the GitHub Environment variables of the matching environment
# (dev / staging / prod; see infra/README.md). `terraform output github_environment_variables`
# prints them in one block.

output "alb_dns_name" { value = module.alb.dns_name }
output "api_base_url" {
  value = local.manage_dns ? "https://${var.domain_name}" : "${local.certificate_arn == null ? "http" : "https"}://${module.alb.dns_name}"
}
output "gemini_secret_arn" { value = aws_secretsmanager_secret.gemini_api_key.arn }
output "jobs_dlq_url" { value = module.jobs_queue.dlq_url }
output "audit_replay_dlq_url" { value = module.audit_replay_queue.dlq_url }
output "cost_dashboard" { value = module.observability.dashboard_name }
output "alarm_topic_arn" { value = module.observability.alarm_topic_arn }
output "db_instance_identifier" { value = module.database.identifier }

output "github_environment_variables" {
  description = "Paste into the GitHub Environment named after var.environment."
  value = {
    AWS_REGION            = var.region
    AWS_DEPLOY_ROLE_ARN   = module.ci_deploy_role.role_arn
    ECR_REPOSITORY_URL    = data.aws_ecr_repository.app.repository_url
    ECS_CLUSTER           = module.cluster.name
    API_SERVICE           = module.api.service_name
    WORKER_SERVICE        = module.worker.service_name
    API_TASK_FAMILY       = module.api.task_definition_family
    WORKER_TASK_FAMILY    = module.worker.task_definition_family
    PRIVATE_SUBNET_IDS    = join(",", module.network.private_subnet_ids)
    API_SECURITY_GROUP_ID = module.api.security_group_id
    DB_INSTANCE_ID        = var.snapshot_before_migrations ? module.database.identifier : ""
    API_BASE_URL          = local.manage_dns ? "https://${var.domain_name}" : "${local.certificate_arn == null ? "http" : "https"}://${module.alb.dns_name}"
  }
}
