data "aws_caller_identity" "current" {}

# Created once per account by infra/shared: images are built once and promoted, never rebuilt.
data "aws_ecr_repository" "app" {
  name = "docintel"
}

locals {
  name       = "docintel-${var.environment}"
  account_id = data.aws_caller_identity.current.account_id
  image      = "${data.aws_ecr_repository.app.repository_url}:${var.image_tag}"
  tracing    = var.tracing_sample_ratio > 0
}

# ------------------------------------------------------------------ foundation
module "network" {
  source                     = "../modules/network"
  name                       = local.name
  region                     = var.region
  azs                        = var.azs
  cidr_block                 = var.vpc_cidr
  single_nat_gateway         = var.single_nat_gateway
  enable_interface_endpoints = var.enable_interface_endpoints
}

module "storage" {
  source        = "../modules/storage"
  bucket_name   = "${local.name}-${local.account_id}" # bucket names are global
  force_destroy = !var.protect_data
}

module "jobs_queue" {
  source = "../modules/queue"
  name   = "${local.name}-jobs"
}

module "audit_replay_queue" {
  source = "../modules/queue"
  name   = "${local.name}-audit-replay"
  # With the handler's 30 s..15 min backoff, 20 receives ride out ~4 h of database outage
  # before the DLQ (3 receives x 180 s = 9 min was too short; found in a live drill).
  max_receive_count = 20
}

module "database" {
  source                     = "../modules/database"
  name                       = local.name
  vpc_id                     = module.network.vpc_id
  subnet_ids                 = module.network.private_subnet_ids
  allowed_security_group_ids = [module.api.security_group_id, module.worker.security_group_id]
  instance_class             = var.db_instance_class
  multi_az                   = var.db_multi_az
  backup_retention_days      = var.db_backup_retention_days
  deletion_protection        = var.protect_data
  skip_final_snapshot        = !var.protect_data
}

module "cluster" {
  source = "../modules/ecs_cluster"
  name   = local.name
}

# ------------------------------------------------------------------ edge: DNS, TLS, ALB, WAF
locals {
  manage_dns      = var.domain_name != null && var.hosted_zone_id != null
  certificate_arn = local.manage_dns ? aws_acm_certificate_validation.api[0].certificate_arn : var.certificate_arn
}

resource "aws_acm_certificate" "api" {
  count             = local.manage_dns ? 1 : 0
  domain_name       = var.domain_name
  validation_method = "DNS" # renews automatically for as long as the validation record exists
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "certificate_validation" {
  for_each = local.manage_dns ? {
    for o in aws_acm_certificate.api[0].domain_validation_options : o.domain_name => o
  } : {}
  zone_id         = var.hosted_zone_id
  name            = each.value.resource_record_name
  type            = each.value.resource_record_type
  records         = [each.value.resource_record_value]
  ttl             = 300
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "api" {
  count                   = local.manage_dns ? 1 : 0
  certificate_arn         = aws_acm_certificate.api[0].arn
  validation_record_fqdns = [for r in aws_route53_record.certificate_validation : r.fqdn]
}

module "alb" {
  source              = "../modules/alb"
  name                = "${local.name}-api"
  vpc_id              = module.network.vpc_id
  subnet_ids          = module.network.public_subnet_ids
  certificate_arn     = local.certificate_arn
  deletion_protection = var.protect_data
}

resource "aws_route53_record" "api" {
  count   = local.manage_dns ? 1 : 0
  zone_id = var.hosted_zone_id
  name    = var.domain_name
  type    = "A"
  alias {
    name                   = module.alb.dns_name
    zone_id                = module.alb.zone_id
    evaluate_target_health = true
  }
}

module "waf" {
  count               = var.waf_rate_limit_per_5min == null ? 0 : 1
  source              = "../modules/waf"
  name                = "${local.name}-api"
  alb_arn             = module.alb.arn
  rate_limit_per_5min = var.waf_rate_limit_per_5min
}

# Container only: the value is set out of band (`aws secretsmanager put-secret-value`) so it never
# lands in Terraform state. Injected into the api and worker tasks below. ECS refuses to start a
# task whose referenced secret has no value, so put the value BEFORE the first deploy
# (infra/README.md). Rotation = put a new value + force a new deployment.
resource "aws_secretsmanager_secret" "gemini_api_key" {
  name                    = "${local.name}/gemini-api-key"
  recovery_window_in_days = 7
}

# ------------------------------------------------------------------ application
locals {
  db_secret = module.database.master_user_secret_arn

  app_environment = merge(
    {
      DOCINTEL_ENV                  = var.environment
      DOCINTEL_LOG_LEVEL            = var.log_level
      DOCINTEL_DB_HOST              = module.database.address
      DOCINTEL_DB_PORT              = tostring(module.database.port)
      DOCINTEL_DB_NAME              = module.database.db_name
      DOCINTEL_DB_SSL_MODE          = "verify-full"
      DOCINTEL_DB_SSL_ROOT_CERT     = "/etc/ssl/certs/rds-global-bundle.pem"
      DOCINTEL_AWS_REGION           = var.region
      DOCINTEL_S3_BUCKET            = module.storage.bucket_name
      DOCINTEL_S3_KMS_KEY_ID        = module.storage.kms_key_arn
      DOCINTEL_SQS_JOBS_URL         = module.jobs_queue.url
      DOCINTEL_SQS_AUDIT_REPLAY_URL = module.audit_replay_queue.url
    },
    local.tracing ? {
      DOCINTEL_TRACING_ENABLED      = "true"
      DOCINTEL_TRACING_SAMPLE_RATIO = tostring(var.tracing_sample_ratio)
      OTEL_EXPORTER_OTLP_ENDPOINT   = "http://127.0.0.1:4318" # the collector sidecar
    } : {},
  )

  # ECS resolves JSON keys inside the RDS-managed secret: <arn>:<json-key>::
  app_secrets = {
    DOCINTEL_DB_USER        = "${local.db_secret}:username::"
    DOCINTEL_DB_PASSWORD    = "${local.db_secret}:password::"
    DOCINTEL_GEMINI_API_KEY = aws_secretsmanager_secret.gemini_api_key.arn
  }
  # Only the execution role (which pulls the image and injects secrets) can read these; the task
  # role the application code runs as cannot call Secrets Manager at all.
  app_secret_arns = [local.db_secret, aws_secretsmanager_secret.gemini_api_key.arn]
}

data "aws_iam_policy_document" "api" {
  statement {
    sid       = "StageAndReadDocuments"
    actions   = ["s3:PutObject", "s3:PutObjectTagging", "s3:GetObject"] # tagged PUT needs PutObjectTagging
    resources = ["${module.storage.bucket_arn}/staging/*", "${module.storage.bucket_arn}/results/*"]
  }
  statement {
    sid       = "BucketHealthCheck" # HeadBucket requires ListBucket
    actions   = ["s3:ListBucket"]
    resources = [module.storage.bucket_arn]
  }
  statement {
    sid       = "BucketKms"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [module.storage.kms_key_arn]
  }
  statement {
    sid       = "EnqueueJobsAndAuditReplays"
    actions   = ["sqs:SendMessage"]
    resources = [module.jobs_queue.arn, module.audit_replay_queue.arn]
  }
}

data "aws_iam_policy_document" "worker" {
  statement {
    sid       = "ProcessDocuments"
    actions   = ["s3:GetObject", "s3:DeleteObject"]
    resources = ["${module.storage.bucket_arn}/staging/*"]
  }
  statement {
    sid       = "WriteResults"
    actions   = ["s3:PutObject", "s3:GetObject"]
    resources = ["${module.storage.bucket_arn}/results/*"]
  }
  statement {
    sid       = "BucketKms"
    actions   = ["kms:GenerateDataKey", "kms:Decrypt"]
    resources = [module.storage.kms_key_arn]
  }
  statement {
    sid = "ConsumeJobs"
    actions = [
      "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility",
      "sqs:GetQueueAttributes",
    ]
    resources = [module.jobs_queue.arn, module.audit_replay_queue.arn]
  }
  statement {
    sid       = "PublishJobsAndAuditReplay" # the reaper re-enqueues stuck jobs
    actions   = ["sqs:SendMessage"]
    resources = [module.jobs_queue.arn, module.audit_replay_queue.arn]
  }
}

module "api" {
  source                    = "../modules/ecs_service"
  name                      = "${local.name}-api"
  region                    = var.region
  cluster_arn               = module.cluster.arn
  cluster_name              = module.cluster.name
  vpc_id                    = module.network.vpc_id
  subnet_ids                = module.network.private_subnet_ids
  image                     = local.image
  port                      = 8000
  environment               = local.app_environment
  secrets                   = local.app_secrets
  secret_arns               = local.app_secret_arns
  task_role_policy_json     = data.aws_iam_policy_document.api.json
  target_group_arn          = module.alb.target_group_arn
  ingress_security_group_id = module.alb.security_group_id
  health_check_command = [
    "CMD", "python", "-c",
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=3)",
  ]
  tracing_enabled = local.tracing

  # Canary: 10 % of traffic to the new revision for canary_bake_minutes, then 100 %; the deployment
  # alarms or failing health checks roll it back automatically.
  deployment_strategy          = "CANARY"
  alternate_target_group_arn   = module.alb.alternate_target_group_arn
  production_listener_rule_arn = module.alb.listener_rule_arn
  canary_bake_minutes          = var.canary_bake_minutes
  deployment_alarm_names       = module.observability.deployment_alarm_names

  desired_count                 = var.api_capacity.min
  min_capacity                  = var.api_capacity.min
  max_capacity                  = var.api_capacity.max
  cpu_target_percent            = 70
  lb_arn_suffix                 = module.alb.arn_suffix
  request_count_per_task_target = 120 # 2 req/s per task: sync calls hold a slot for up to 30 s
}

module "worker" {
  source                = "../modules/ecs_service"
  name                  = "${local.name}-worker"
  region                = var.region
  cluster_arn           = module.cluster.arn
  cluster_name          = module.cluster.name
  vpc_id                = module.network.vpc_id
  subnet_ids            = module.network.private_subnet_ids
  image                 = local.image
  command               = ["python", "-m", "docintel.worker"]
  environment           = local.app_environment
  secrets               = local.app_secrets
  secret_arns           = local.app_secret_arns
  task_role_policy_json = data.aws_iam_policy_document.worker.json
  capacity_provider     = var.worker_capacity_provider
  tracing_enabled       = local.tracing
  desired_count         = var.worker_capacity.min
  min_capacity          = var.worker_capacity.min
  max_capacity          = var.worker_capacity.max
  # 16 jobs in flight per task x (2 min acceptable queue wait / ~20 s per job) = ~96 queued per task.
  backlog_queue_name      = module.jobs_queue.name
  backlog_per_task_target = 96
}

# ------------------------------------------------------------------ CI/CD
module "ci_deploy_role" {
  source             = "../modules/ci_oidc"
  name               = "${local.name}-github-deploy"
  region             = var.region
  github_repository  = var.github_repository
  github_environment = var.environment
  ecr_repository_arn = data.aws_ecr_repository.app.arn
  allow_image_push   = var.environment == "dev" # dev builds; staging/prod deploy the same image
  db_instance_arn    = var.snapshot_before_migrations ? module.database.arn : null
  ecs_cluster_name   = module.cluster.name
  task_family_prefix = local.name
  passable_role_arns = [
    module.api.task_role_arn, module.api.execution_role_arn,
    module.worker.task_role_arn, module.worker.execution_role_arn,
  ]
  passable_infrastructure_role_arns = module.api.infrastructure_role_arns
}

# ------------------------------------------------------------------ maintenance + observability
# Nightly retention (python -m docintel.maintenance.retention) as a one-off task on the api's task
# definition family (latest revision): same image, same DB credentials, no extra service to run.
data "aws_iam_policy_document" "scheduler_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["scheduler.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [local.account_id]
    }
  }
}

resource "aws_iam_role" "retention_scheduler" {
  name               = "${local.name}-retention-scheduler"
  assume_role_policy = data.aws_iam_policy_document.scheduler_assume.json
}

data "aws_iam_policy_document" "retention_scheduler" {
  statement {
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:task-definition/${module.api.task_definition_family}*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [module.cluster.arn]
    }
  }
  statement {
    actions   = ["iam:PassRole"]
    resources = [module.api.task_role_arn, module.api.execution_role_arn]
  }
}

resource "aws_iam_role_policy" "retention_scheduler" {
  name   = "run-retention-task"
  role   = aws_iam_role.retention_scheduler.id
  policy = data.aws_iam_policy_document.retention_scheduler.json
}

resource "aws_scheduler_schedule" "retention" {
  name                         = "${local.name}-retention"
  schedule_expression          = "cron(30 3 * * ? *)" # 03:30 UTC daily
  schedule_expression_timezone = "UTC"
  flexible_time_window {
    mode = "OFF"
  }
  target {
    arn      = module.cluster.arn
    role_arn = aws_iam_role.retention_scheduler.arn
    ecs_parameters {
      task_definition_arn = "arn:aws:ecs:${var.region}:${local.account_id}:task-definition/${module.api.task_definition_family}"
      launch_type         = "FARGATE"
      network_configuration {
        subnets          = module.network.private_subnet_ids
        security_groups  = [module.api.security_group_id]
        assign_public_ip = false
      }
    }
    input = jsonencode({
      containerOverrides = [{ name = "app", command = ["python", "-m", "docintel.maintenance.retention"] }]
    })
    retry_policy {
      maximum_retry_attempts = 2
    }
  }
}

module "observability" {
  source               = "../modules/observability"
  name                 = local.name
  region               = var.region
  environment          = var.environment
  daily_cost_alarm_usd = var.daily_cost_alarm_usd
  monthly_budget_usd   = var.monthly_budget_usd
  alarm_email          = var.alarm_email
  replay_dlq_name      = module.audit_replay_queue.dlq_name
  jobs_dlq_name        = module.jobs_queue.dlq_name
  alb_arn_suffix       = module.alb.arn_suffix
}
