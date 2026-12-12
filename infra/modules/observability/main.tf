# Cost, audit-health and reliability alarms built on the EMF metrics the service emits (namespace
# DocIntel) plus the AWS/ApplicationELB and AWS/SQS metrics, all routed to one SNS topic.
# Every alarm names its runbook in doc/runbooks/.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

variable "name" { type = string }
variable "region" { type = string }
variable "environment" { type = string }
variable "replay_dlq_name" { type = string }
variable "jobs_dlq_name" { type = string }
variable "alb_arn_suffix" { type = string }

variable "daily_cost_alarm_usd" {
  type    = number
  default = 5
}

variable "alarm_email" {
  description = "Subscribed to the alarm topic (confirm the email AWS sends). Null = topic only."
  type        = string
  default     = null
}

variable "error_rate_percent" {
  description = "ALB 5xx share of requests that pages, evaluated per minute (3 of 5 minutes)."
  type        = number
  default     = 5
}

variable "monthly_budget_usd" {
  description = "AWS spend (all services, this environment's Environment tag) that alerts at 80 % forecast and 100 % actual. Null = no budget."
  type        = number
  default     = null
}

locals {
  ns            = "DocIntel"
  alarm_actions = [aws_sns_topic.alarms.arn]
  runbooks      = "doc/runbooks"
}

# Unencrypted on purpose: CloudWatch cannot publish to a topic encrypted with the AWS-managed
# aws/sns key, alarm payloads carry no customer data, and a dedicated CMK costs $1/month per env.
resource "aws_sns_topic" "alarms" {
  name = "${var.name}-alarms"
}

data "aws_caller_identity" "current" {}

# CloudWatch alarms publish under the default topic policy; AWS Budgets needs an explicit grant.
data "aws_iam_policy_document" "alarms_topic" {
  statement {
    sid       = "OwnerAccount"
    actions   = ["sns:Publish", "sns:Subscribe", "sns:GetTopicAttributes", "sns:SetTopicAttributes"]
    resources = [aws_sns_topic.alarms.arn]
    principals {
      type        = "AWS"
      identifiers = ["arn:aws:iam::${data.aws_caller_identity.current.account_id}:root"]
    }
  }
  statement {
    sid       = "CloudWatchAndBudgets"
    actions   = ["sns:Publish"]
    resources = [aws_sns_topic.alarms.arn]
    principals {
      type        = "Service"
      identifiers = ["cloudwatch.amazonaws.com", "budgets.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "aws:SourceAccount"
      values   = [data.aws_caller_identity.current.account_id]
    }
  }
}

resource "aws_sns_topic_policy" "alarms" {
  arn    = aws_sns_topic.alarms.arn
  policy = data.aws_iam_policy_document.alarms_topic.json
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alarm_email == null ? 0 : 1
  topic_arn = aws_sns_topic.alarms.arn
  protocol  = "email"
  endpoint  = var.alarm_email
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
  alarm_description   = "Model spend exceeded ${var.daily_cost_alarm_usd} USD in a day (runaway retries, abuse or a pricing change). Runbook: ${local.runbooks}/cost-spike.md"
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
  alarm_description   = "Audit records could not be replayed into Postgres after max receives. Runbook: ${local.runbooks}/dlq-redrive.md"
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

resource "aws_cloudwatch_metric_alarm" "jobs_dlq" {
  alarm_name          = "${var.name}-jobs-dlq"
  alarm_description   = "Extraction jobs exhausted their receives (poison message or a worker crash loop). Runbook: ${local.runbooks}/dlq-redrive.md"
  namespace           = "AWS/SQS"
  metric_name         = "ApproximateNumberOfMessagesVisible"
  dimensions          = { QueueName = var.jobs_dlq_name }
  statistic           = "Maximum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
}

# Error *rate*, not count: 5 errors in 10 requests is an incident, 5 in 50,000 is noise. Below
# 20 requests a minute the ratio is meaningless, so the expression reports 0 there.
resource "aws_cloudwatch_metric_alarm" "api_5xx_rate" {
  alarm_name          = "${var.name}-api-5xx-rate"
  alarm_description   = "More than ${var.error_rate_percent}% of API requests returned 5xx. Check /health/ready to see which dependency failed; runbooks: ${local.runbooks}/gemini-outage.md, ${local.runbooks}/db-degraded.md"
  comparison_operator = "GreaterThanThreshold"
  threshold           = var.error_rate_percent
  evaluation_periods  = 5
  datapoints_to_alarm = 3
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions

  metric_query {
    id          = "rate"
    expression  = "IF(requests >= 20, 100 * (target5xx + elb5xx) / requests, 0)"
    label       = "5xx %"
    return_data = true
  }
  metric_query {
    id = "requests"
    metric {
      namespace   = "AWS/ApplicationELB"
      metric_name = "RequestCount"
      dimensions  = { LoadBalancer = var.alb_arn_suffix }
      stat        = "Sum"
      period      = 60
    }
  }
  metric_query {
    id = "target5xx"
    metric {
      namespace   = "AWS/ApplicationELB"
      metric_name = "HTTPCode_Target_5XX_Count"
      dimensions  = { LoadBalancer = var.alb_arn_suffix }
      stat        = "Sum"
      period      = 60
    }
  }
  metric_query {
    id = "elb5xx" # 502/503/504 produced by the ALB itself: no healthy target, target timeout
    metric {
      namespace   = "AWS/ApplicationELB"
      metric_name = "HTTPCode_ELB_5XX_Count"
      dimensions  = { LoadBalancer = var.alb_arn_suffix }
      stat        = "Sum"
      period      = 60
    }
  }
}

# CircuitOpen is emitted on breaker transitions only (1 = OPEN, 0 = CLOSED/HALF_OPEN). In a
# sustained outage the breaker cycles OPEN -> HALF_OPEN -> OPEN every ~30 s, so the per-minute
# maximum stays at 1; one blip that recovers does not reach 3 of 5 minutes. Any model counts:
# primary open with fallback serving is degraded (lower accuracy, different cost) and worth a look.
resource "aws_cloudwatch_metric_alarm" "circuit_open" {
  alarm_name          = "${var.name}-model-circuit-open"
  alarm_description   = "A model circuit breaker keeps opening: the provider is failing or throttling. Runbook: ${local.runbooks}/gemini-outage.md"
  namespace           = local.ns
  metric_name         = "CircuitOpen"
  dimensions          = { Env = var.environment }
  statistic           = "Maximum"
  period              = 60
  evaluation_periods  = 5
  datapoints_to_alarm = 3
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
  alarm_actions       = local.alarm_actions
  ok_actions          = local.alarm_actions
}

# Deployment guard for canaries: an absolute count reacts at low traffic, where the rate alarm
# (which needs >= 20 requests a minute) can't. Not routed to on-call: ECS acts on it by rolling the
# deployment back, and the deploy job fails loudly. 2 of 3 minutes so one unlucky request doesn't.
resource "aws_cloudwatch_metric_alarm" "api_5xx_burst" {
  alarm_name          = "${var.name}-api-5xx-burst"
  alarm_description   = "Deployment guard: 5+ target 5xx a minute. ECS rolls back an in-progress deployment when this fires."
  namespace           = "AWS/ApplicationELB"
  metric_name         = "HTTPCode_Target_5XX_Count"
  dimensions          = { LoadBalancer = var.alb_arn_suffix }
  statistic           = "Sum"
  period              = 60
  evaluation_periods  = 3
  datapoints_to_alarm = 2
  threshold           = 5
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}

# Whole-environment AWS spend (needs the `Environment` cost-allocation tag activated once in
# Billing). Complements the model-spend alarm: Gemini isn't on the AWS bill, NAT and RDS are.
resource "aws_budgets_budget" "monthly" {
  count        = var.monthly_budget_usd == null ? 0 : 1
  name         = "${var.name}-monthly"
  budget_type  = "COST"
  limit_amount = tostring(var.monthly_budget_usd)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  cost_filter {
    name   = "TagKeyValue"
    values = [format("user:Environment$%s", var.environment)] # "$${" would be an escaped literal
  }

  notification {
    comparison_operator       = "GREATER_THAN"
    threshold                 = 80
    threshold_type            = "PERCENTAGE"
    notification_type         = "FORECASTED"
    subscriber_sns_topic_arns = [aws_sns_topic.alarms.arn]
  }
  notification {
    comparison_operator       = "GREATER_THAN"
    threshold                 = 100
    threshold_type            = "PERCENTAGE"
    notification_type         = "ACTUAL"
    subscriber_sns_topic_arns = [aws_sns_topic.alarms.arn]
  }

  depends_on = [aws_sns_topic_policy.alarms]
}

output "dashboard_name" { value = aws_cloudwatch_dashboard.cost.dashboard_name }
output "alarm_topic_arn" { value = aws_sns_topic.alarms.arn }
output "deployment_alarm_names" {
  description = "Alarms that roll back an in-progress api deployment."
  value       = [aws_cloudwatch_metric_alarm.api_5xx_burst.alarm_name, aws_cloudwatch_metric_alarm.api_5xx_rate.alarm_name]
}
