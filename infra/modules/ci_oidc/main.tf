# GitHub Actions -> AWS via OIDC: no long-lived AWS keys stored in GitHub.

terraform {
  required_providers {
    aws = { source = "hashicorp/aws" }
  }
}

variable "name" { type = string }
variable "region" { type = string }
variable "github_repository" { type = string } # "org/repo"

variable "github_environment" {
  description = "Only jobs running in this GitHub Environment (with its protection rules) can assume the role."
  type        = string
}

variable "allow_image_push" {
  description = "Only the environment that builds the image (dev) may push; later stages promote that same image."
  type        = bool
  default     = false
}

variable "db_instance_arn" {
  description = "When set, the role may snapshot this instance before migrations and prune old pre-migration snapshots."
  type        = string
  default     = null
}

variable "ecr_repository_arn" { type = string }
variable "ecs_cluster_name" { type = string }
variable "task_family_prefix" { type = string }
variable "passable_role_arns" { type = list(string) }

variable "passable_infrastructure_role_arns" {
  description = "Roles ECS itself uses (canary traffic shifting); UpdateService on such a service passes them."
  type        = list(string)
  default     = []
}

data "aws_caller_identity" "current" {}

locals {
  oidc_url    = "token.actions.githubusercontent.com"
  account_id  = data.aws_caller_identity.current.account_id
  cluster_arn = "arn:aws:ecs:${var.region}:${local.account_id}:cluster/${var.ecs_cluster_name}"
  db_name     = var.db_instance_arn == null ? "" : element(split(":", var.db_instance_arn), 6)
}

# Created once per account by infra/shared.
data "aws_iam_openid_connect_provider" "github" {
  url = "https://${local.oidc_url}"
}

data "aws_iam_policy_document" "trust" {
  statement {
    actions = ["sts:AssumeRoleWithWebIdentity"]
    principals {
      type        = "Federated"
      identifiers = [data.aws_iam_openid_connect_provider.github.arn]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_url}:aud"
      values   = ["sts.amazonaws.com"]
    }
    condition {
      test     = "StringEquals"
      variable = "${local.oidc_url}:sub"
      values   = ["repo:${var.github_repository}:environment:${var.github_environment}"]
    }
  }
}

resource "aws_iam_role" "deploy" {
  name                 = var.name
  assume_role_policy   = data.aws_iam_policy_document.trust.json
  max_session_duration = 3600
}

data "aws_iam_policy_document" "deploy" {
  statement {
    sid       = "EcrAuth"
    actions   = ["ecr:GetAuthorizationToken"]
    resources = ["*"]
  }

  statement {
    sid = "EcrRead" # every stage verifies the promoted image exists before deploying it
    actions = [
      "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
      "ecr:DescribeImages",
    ]
    resources = [var.ecr_repository_arn]
  }

  dynamic "statement" {
    for_each = var.allow_image_push ? [1] : []
    content {
      sid = "EcrPush"
      actions = [
        "ecr:InitiateLayerUpload", "ecr:UploadLayerPart", "ecr:CompleteLayerUpload", "ecr:PutImage",
      ]
      resources = [var.ecr_repository_arn]
    }
  }

  dynamic "statement" {
    for_each = var.db_instance_arn == null ? [] : [1]
    content {
      sid       = "PreMigrationSnapshot"
      actions   = ["rds:CreateDBSnapshot", "rds:AddTagsToResource"]
      resources = [var.db_instance_arn, "arn:aws:rds:${var.region}:${local.account_id}:snapshot:${local.db_name}-pre-migrate-*"]
    }
  }

  dynamic "statement" {
    for_each = var.db_instance_arn == null ? [] : [1]
    content {
      sid       = "ManagePreMigrationSnapshots"
      actions   = ["rds:DescribeDBSnapshots", "rds:DeleteDBSnapshot"]
      resources = [var.db_instance_arn, "arn:aws:rds:${var.region}:${local.account_id}:snapshot:${local.db_name}-pre-migrate-*"]
    }
  }

  statement {
    sid       = "TaskDefinitions" # these actions do not support resource-level permissions
    actions   = ["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition"]
    resources = ["*"]
  }

  statement {
    sid       = "Services"
    actions   = ["ecs:UpdateService", "ecs:DescribeServices"]
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:service/${var.ecs_cluster_name}/*"]
  }

  statement {
    sid       = "MigrationTask"
    actions   = ["ecs:RunTask"]
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:task-definition/${var.task_family_prefix}*"]
    condition {
      test     = "ArnEquals"
      variable = "ecs:cluster"
      values   = [local.cluster_arn]
    }
  }

  statement {
    sid       = "MigrationTaskStatus"
    actions   = ["ecs:DescribeTasks"]
    resources = ["arn:aws:ecs:${var.region}:${local.account_id}:task/${var.ecs_cluster_name}/*"]
  }

  statement {
    sid       = "PassTaskRoles"
    actions   = ["iam:PassRole"]
    resources = var.passable_role_arns
    condition {
      test     = "StringEquals"
      variable = "iam:PassedToService"
      values   = ["ecs-tasks.amazonaws.com"]
    }
  }

  dynamic "statement" {
    for_each = length(var.passable_infrastructure_role_arns) > 0 ? [1] : []
    content {
      sid       = "PassEcsInfrastructureRoles"
      actions   = ["iam:PassRole"]
      resources = var.passable_infrastructure_role_arns
      condition {
        test     = "StringEquals"
        variable = "iam:PassedToService"
        values   = ["ecs.amazonaws.com"]
      }
    }
  }

  statement {
    sid       = "DeploymentStatus" # what the pipeline prints when a canary is rolled back
    actions   = ["ecs:ListServiceDeployments", "ecs:DescribeServiceDeployments"]
    resources = ["*"]
  }
}

resource "aws_iam_role_policy" "deploy" {
  name   = "deploy"
  role   = aws_iam_role.deploy.id
  policy = data.aws_iam_policy_document.deploy.json
}

output "role_arn" { value = aws_iam_role.deploy.arn }
