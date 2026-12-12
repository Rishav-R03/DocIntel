variable "name" { type = string }
variable "region" { type = string }
variable "cluster_arn" { type = string }
variable "cluster_name" { type = string }
variable "vpc_id" { type = string }
variable "subnet_ids" { type = list(string) }
variable "image" { type = string }

variable "command" {
  type    = list(string)
  default = null
}

variable "port" {
  type    = number
  default = null
}

variable "cpu" {
  type    = number
  default = 1024
}

variable "memory" {
  type    = number
  default = 2048
}

variable "cpu_architecture" {
  type    = string
  default = "X86_64"
}

variable "environment" {
  type    = map(string)
  default = {}
}

variable "secrets" {
  description = "Env var name -> Secrets Manager valueFrom (ARN, optionally ARN:json-key::)."
  type        = map(string)
  default     = {}
}

variable "secret_arns" {
  description = "Secret ARNs the execution role may read to inject `secrets`."
  type        = list(string)
  default     = []
}

variable "task_role_policy_json" {
  description = "IAM policy for the application itself (S3, SQS, KMS)."
  type        = string
  default     = null
}

variable "health_check_command" {
  type    = list(string)
  default = null
}

variable "stop_timeout" {
  description = "Seconds between SIGTERM and SIGKILL (Fargate max 120)."
  type        = number
  default     = 30
}

variable "target_group_arn" {
  type    = string
  default = null
}

variable "ingress_security_group_id" {
  type    = string
  default = null
}

variable "capacity_provider" {
  type    = string
  default = "FARGATE"
}

variable "desired_count" {
  type    = number
  default = 1
}

variable "enable_autoscaling" {
  type    = bool
  default = true
}

variable "min_capacity" {
  type    = number
  default = 1
}

variable "max_capacity" {
  type    = number
  default = 4
}

variable "cpu_target_percent" {
  type    = number
  default = 70
}

variable "log_retention_days" {
  type    = number
  default = 30
}

# ------------------------------------------------------------------ deployments
variable "deployment_strategy" {
  description = "ROLLING (workers) or CANARY (behind the ALB: needs alternate TG + listener rule)."
  type        = string
  default     = "ROLLING"
  validation {
    condition     = contains(["ROLLING", "CANARY"], var.deployment_strategy)
    error_message = "deployment_strategy must be ROLLING or CANARY."
  }
}

variable "alternate_target_group_arn" {
  type    = string
  default = null
}

variable "production_listener_rule_arn" {
  type    = string
  default = null
}

variable "canary_percent" {
  description = "Share of traffic the new revision gets during the canary step."
  type        = number
  default     = 10
}

variable "canary_bake_minutes" {
  description = "How long the canary runs at canary_percent before ECS shifts the rest."
  type        = number
  default     = 10
}

variable "bake_time_minutes" {
  description = "After 100 % shift, the old revision stays up this long so a rollback is instant."
  type        = number
  default     = 5
}

variable "deployment_alarm_names" {
  description = "CloudWatch alarms that, if they fire during a deployment, roll it back automatically."
  type        = list(string)
  default     = []
}

# ------------------------------------------------------------------ extra autoscaling signals
variable "lb_arn_suffix" {
  description = "With request_count_per_task_target: scale on ALB requests per running task."
  type        = string
  default     = null
}

variable "request_count_per_task_target" {
  description = "Target requests per task per minute (target-group independent, so it survives blue/green swaps)."
  type        = number
  default     = null
}

variable "backlog_queue_name" {
  description = "With backlog_per_task_target: scale on visible SQS messages per running task."
  type        = string
  default     = null
}

variable "backlog_per_task_target" {
  description = "Acceptable queued jobs per task = target queue wait / avg job time x concurrency."
  type        = number
  default     = null
}

# ------------------------------------------------------------------ tracing
variable "tracing_enabled" {
  description = "Adds an ADOT collector sidecar (OTLP on localhost:4318 -> X-Ray) and the X-Ray write permissions."
  type        = bool
  default     = false
}

variable "otel_collector_image" {
  type    = string
  default = "public.ecr.aws/aws-observability/aws-otel-collector:v0.51.0"
}
