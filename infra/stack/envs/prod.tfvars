# prod: same shape as staging, larger sizes. On-demand workers (Spot reclaims would add retry
# latency to customer jobs), 14-day PITR, sampled tracing.
environment       = "prod"
region            = "us-east-1"
azs               = ["us-east-1a", "us-east-1b", "us-east-1c"]
github_repository = "Rishav-R03/DocIntel"
vpc_cidr          = "10.42.0.0/16"

single_nat_gateway         = false
enable_interface_endpoints = true
db_instance_class          = "db.m7g.large"
db_multi_az                = true
db_backup_retention_days   = 14
protect_data               = true
worker_capacity_provider   = "FARGATE"
api_capacity               = { min = 2, max = 10 }
worker_capacity            = { min = 2, max = 10 }

# domain_name    = "api.example.com"
# hosted_zone_id = "Z0123456789ABCDEFGHIJ"
waf_rate_limit_per_5min = 2000

tracing_sample_ratio       = 0.1 # parent-based: a kept request is kept end to end, through SQS
canary_bake_minutes        = 10
snapshot_before_migrations = true

daily_cost_alarm_usd = 50
monthly_budget_usd   = 900
# alarm_email = "oncall@example.com"
