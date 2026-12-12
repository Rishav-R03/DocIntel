# Infrastructure (Terraform)

```text
shared/        account-wide, applied once: ECR repository (images are promoted, never rebuilt)
               + GitHub OIDC provider
stack/         ONE root module for every environment
  envs/        dev.tfvars · staging.tfvars · prod.tfvars   <- the only per-environment differences
               <env>.backend.hcl.example                    <- state location per environment
modules/       network · storage (S3+KMS) · queue (SQS+DLQ) · database (RDS) · ecr · ecs_cluster
               ecs_service (Fargate service, canary deploys, autoscaling, OTel sidecar)
               alb (blue/green target groups) · waf · observability (alarms, SNS, budget) · ci_oidc
```

Requires Terraform ≥ 1.11 and AWS provider ~> 6.0 (validated against 6.75). No local install
needed: `docker run hashicorp/terraform:1.11.4 ...` works.

**Why one root for all environments:** staging and prod can't drift apart structurally, because
there is only one structure. Anything that decides cost, resilience or data safety is a variable
**without a default**, so each tfvars must choose it explicitly. CI evaluates every tfvars file
against the variables (`scripts/check_tfvars.sh`).

| | dev | staging | prod |
|---|---|---|---|
| NAT gateways | 1 | 1 per AZ | 1 per AZ (3 AZs) |
| VPC interface endpoints | no | yes | yes |
| RDS | t4g.micro, single-AZ, 1-day PITR | t4g.small, Multi-AZ, 7-day PITR | m7g.large, Multi-AZ, 14-day PITR |
| Deletion protection / final snapshot | no | yes | yes |
| Workers | Spot, 1–2 | Spot, 1–4 | On-demand, 2–10 |
| API tasks | 1–2 | 2–4 | 2–10 |
| WAF (per-IP rate limit) | no | 2,000 / 5 min | 2,000 / 5 min |
| Tracing sample | 100 % | 100 % | 10 % |
| Canary bake | 2 min | 10 min | 10 min |
| Pre-migration snapshot | no | yes | yes |

The table summarises the tfvars; the tfvars files are the source of truth.

## Bootstrap (per AWS account, then per environment)

1. **State bucket:** a versioned, encrypted S3 bucket for Terraform state, once per account.
2. **Shared resources**, once per account:
   ```bash
   cd infra/shared
   cp shared.backend.hcl.example shared.backend.hcl     # set the bucket
   terraform init -backend-config=shared.backend.hcl
   terraform apply -var region=us-east-1
   ```
3. **Each environment** (dev first):
   ```bash
   cd infra/stack
   cp envs/dev.backend.hcl.example envs/dev.backend.hcl  # set the bucket
   terraform init -reconfigure -backend-config=envs/dev.backend.hcl
   terraform apply -var-file=envs/dev.tfvars
   ```
   `-reconfigure` matters when switching environments in the same checkout: it points the
   working directory at that environment's state. The services start on image tag `initial`,
   which doesn't exist, so their tasks fail until the first deploy. This is expected.
4. **Gemini key** (required: it's injected into the api and worker tasks, and ECS won't start a
   task whose secret has no value). Set it out of band so it never enters Terraform state, and
   from a file so it never enters shell history:
   ```bash
   aws secretsmanager put-secret-value --secret-id "$(terraform output -raw gemini_secret_arn)" --secret-string file://gemini.key
   rm gemini.key
   ```
   Rotation: put a new value, then `aws ecs update-service --force-new-deployment` for both services.
5. **GitHub:** create Environments `dev`, `staging`, `prod`. For each, paste
   `terraform output github_environment_variables` as environment **variables** (no secrets
   needed: AWS access is OIDC). On **prod**, add a protection rule with required reviewers: that
   is the manual approval gate of the pipeline.
6. **Alarms** go to the SNS topic `docintel-<env>-alarms`. Set `alarm_email` (and confirm the
   subscription) or subscribe your pager. Each alarm's description links its runbook in
   [doc/runbooks/](../doc/runbooks/README.md).
7. **Budgets:** activate the `Environment` cost-allocation tag once in Billing → Cost allocation
   tags; the per-environment budgets filter on it.
8. **DNS (optional):** set `domain_name` + `hosted_zone_id` in the tfvars for a DNS-validated ACM
   certificate and an alias record; or `certificate_arn` to bring your own.
9. Push to `main`. CI runs, then `Deploy` builds once and promotes dev → staging → prod.

## Ownership split

Terraform owns the infrastructure and the **initial** task definitions. CI owns **task-definition
revisions** (the image tag). `aws_ecs_service` ignores `task_definition` and `desired_count`
drift, and the ALB listener rule ignores its weights (ECS shifts them during canaries), so a later
`terraform apply` never rolls back a deploy, fights autoscaling, or flips live traffic.

## Not applied yet

Everything here is validated (`terraform validate`, tfvars check, actionlint, shellcheck) but has
not been applied to an AWS account. The first apply will surface what validation can't: IAM
propagation timing, service quotas, and the canary configuration's runtime behaviour. The
canary and restore drills ([deploy-and-rollback.md](../doc/runbooks/deploy-and-rollback.md),
[db-restore.md](../doc/runbooks/db-restore.md)) are the acceptance tests for that first apply.
