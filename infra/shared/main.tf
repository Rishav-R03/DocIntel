# Account-wide resources, applied once, before any environment stack:
# * the ECR repository: images are built once and the same digest is promoted dev -> staging -> prod
#   (rebuilding per environment would mean prod runs something staging never tested);
# * the GitHub OIDC provider: IAM allows one per URL per account.
#
#   terraform init -backend-config=shared.backend.hcl && terraform apply -var region=us-east-1

terraform {
  required_version = ">= 1.11"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 6.0"
    }
  }
  backend "s3" {}
}

variable "region" { type = string }

provider "aws" {
  region = var.region
  default_tags {
    tags = { Project = "docintel", Environment = "shared", ManagedBy = "terraform" }
  }
}

module "ecr" {
  source = "../modules/ecr"
  name   = "docintel"
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

output "ecr_repository_url" { value = module.ecr.repository_url }
output "ecr_repository_arn" { value = module.ecr.repository_arn }
output "github_oidc_provider_arn" { value = aws_iam_openid_connect_provider.github.arn }
