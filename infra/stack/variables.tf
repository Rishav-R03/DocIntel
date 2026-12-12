# One root module for every environment; envs/<env>.tfvars is the only thing that differs.
# Variables that decide cost, resilience or data safety deliberately have NO default: a tfvars that
# forgets one fails at plan time instead of silently giving prod the dev setting.

variable "environment" {
  type = string
  validation {
    condition     = contains(["dev", "staging", "prod"], var.environment)
    error_message = "environment must be dev, staging or prod."
  }
}

variable "region" { type = string }
variable "azs" { type = list(string) }

variable "github_repository" {
  description = "GitHub repo allowed to deploy, as org/repo."
  type        = string
}

variable "vpc_cidr" {
  description = "Distinct per environment so VPCs can be peered later without renumbering."
  type        = string
}

# ------------------------------------------------------------------ resilience / cost (no defaults)
variable "single_nat_gateway" {
  description = "true: one NAT (cheap, egress dies with its AZ). false: one per AZ."
  type        = bool
}

variable "enable_interface_endpoints" {
  description = "Private endpoints for SQS/Secrets/ECR/Logs instead of NAT (~$7/month each per AZ)."
  type        = bool
}

variable "db_instance_class" { type = string }

variable "db_multi_az" {
  description = "Synchronous standby in a second AZ; ~60-120 s automatic failover."
  type        = bool
}

variable "db_backup_retention_days" {
  description = "Point-in-time recovery window (RDS automated backups)."
  type        = number
}

variable "protect_data" {
  description = "Deletion protection on RDS + ALB, final snapshot on destroy, no force-destroy of the bucket."
  type        = bool
}

variable "worker_capacity_provider" {
  description = "FARGATE_SPOT (~70 % cheaper, interruptible: SQS redelivers) or FARGATE."
  type        = string
}

variable "api_capacity" {
  type = object({ min = number, max = number })
}

variable "worker_capacity" {
  type = object({ min = number, max = number })
}

# ------------------------------------------------------------------ edge
variable "domain_name" {
  description = "e.g. api.staging.example.com. With hosted_zone_id: ACM certificate (DNS-validated) + alias record."
  type        = string
  default     = null
}

variable "hosted_zone_id" {
  type    = string
  default = null
}

variable "certificate_arn" {
  description = "Bring-your-own certificate when DNS is managed elsewhere. Ignored when domain_name is set."
  type        = string
  default     = null
}

variable "waf_rate_limit_per_5min" {
  description = "Requests per client IP per 5 minutes before WAF blocks (429). Null = no WAF."
  type        = number
  default     = null
}

# ------------------------------------------------------------------ app
variable "image_tag" {
  description = "Tag for the *initial* task definitions. CI deploys replace it with git SHAs."
  type        = string
  default     = "initial"
}

variable "log_level" {
  type    = string
  default = "INFO"
}

variable "tracing_sample_ratio" {
  description = "Share of new traces kept (parent-based: a sampled request stays sampled through SQS and the worker). 0 disables tracing and the collector sidecar."
  type        = number
}

# ------------------------------------------------------------------ deployments
variable "canary_bake_minutes" {
  description = "Time at 10 % traffic before the canary is promoted."
  type        = number
  default     = 10
}

variable "snapshot_before_migrations" {
  description = "Let the deploy role snapshot RDS before each migration (staging/prod)."
  type        = bool
  default     = false
}

# ------------------------------------------------------------------ alerting / cost
variable "daily_cost_alarm_usd" {
  description = "Alarm when model spend (from EMF metrics) exceeds this per day."
  type        = number
}

variable "monthly_budget_usd" {
  description = "AWS Budget for this environment's tagged resources. Null = none."
  type        = number
  default     = null
}

variable "alarm_email" {
  description = "On-call address subscribed to the alarm SNS topic. Null = topic only (subscribe a pager later)."
  type        = string
  default     = null
}
