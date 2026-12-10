# Cost and audit-health visibility built on the EMF metrics the service emits (namespace DocIntel).
# Full RED dashboards, breaker metrics and on-call routing arrive in Phase 6.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

variable "name" { type = string }
variable "region" { type = string }
variable "environment" { type = string }
variable "replay_dlq_name" { type = string }

variable "daily_cost_alarm_usd" {
  type    = number
  default = 5
}

variable "alarm_topic_arn" {
  type    = string
  default = null
}

locals {
  ns            = "DocIntel"
  alarm_actions = var.alarm_topic_arn == null ? [] : [var.alarm_topic_arn]
}

resource "aws_cloudwatch_dashboard" "cost" {
  dashboard_name = "${var.name}-cost"
  dashboard_body = jsonencode({
    widgets = [
      {
        type = "metric", x = 0, y = 0, width = 12, height = 6
        properties = {
          title   = "Model spend (USD per hour)"
          region  = var.region
          stat    = "Sum"
          period  = 3600
          view    = "timeSeries"
          stacked = true
          metrics = [[{ expression = "SEARCH('{${local.ns},Env,Model,SchemaId} MetricName=\"CostUSD\" Env=\"${var.environment}\"', 'Sum', 3600)", id = "spend", label = "" }]]
        }
      },
      {
        type = "metric", x = 12, y = 0, width = 12, height = 6
        properties = {
          title   = "Spend today (USD)"
          region  = var.region
          view    = "singleValue"
          stat    = "Sum"
          period  = 86400
          metrics = [[local.ns, "CostUSD", "Env", var.environment]]
        }
      },
      {
        type = "metric", x = 0, y = 6, width = 12, height = 6
        properties = {
          title   = "Tokens per hour"
          region  = var.region
          stat    = "Sum"
          period  = 3600
          stacked = true
          metrics = [
            [local.ns, "InputTokens", "Env", var.environment],
            [local.ns, "OutputTokens", "Env", var.environment],
            [local.ns, "ThinkingTokens", "Env", var.environment],
          ]
        }
      },
      {
        type = "metric", x = 12, y = 6, width = 12, height = 6
        properties = {
          title   = "Model calls by outcome"
          region  = var.region
          stat    = "Sum"
          period  = 300
          metrics = [[{ expression = "SEARCH('{${local.ns},Env,Outcome} MetricName=\"ModelCalls\" Env=\"${var.environment}\"', 'Sum', 300)", id = "calls", label = "" }]]
        }
      },
      {
        type = "metric", x = 0, y = 12, width = 24, height = 6
        properties = {
          title  = "Model latency (ms)"
          region = var.region
          period = 300
          metrics = [
            [local.ns, "ModelLatency", "Env", var.environment, { stat = "p50", label = "p50" }],
            [local.ns, "ModelLatency", "Env", var.environment, { stat = "p95", label = "p95" }],
            [local.ns, "ModelLatency", "Env", var.environment, { stat = "p99", label = "p99" }],
          ]
        }
      },
    ]
  })
}

resource "aws_cloudwatch_metric_alarm" "daily_spend" {
  alarm_name          = "${var.name}-daily-model-spend"
  alarm_description   = "Model spend exceeded ${var.daily_cost_alarm_usd} USD in a day (runaway retries, abuse or a pricing change)."
  namespace           = local.ns
  metric_name         = "CostUSD"
  dimensions          = { Env = var.environment }
  statistic           = "Sum"
  period              = 86400
  evaluation_periods  = 1
  threshold           = var.daily_cost_alarm_usd
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

resource "aws_cloudwatch_metric_alarm" "audit_replay_dlq" {
  alarm_name          = "${var.name}-audit-replay-dlq"
  alarm_description   = "Audit records could not be replayed into Postgres after max receives: inspect and redrive the DLQ."
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = var.replay_dlq_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

output "dashboard_name" { value = aws_cloudwatch_dashboard.cost.dashboard_name }
