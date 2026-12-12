# staging: prod's SHAPE (Multi-AZ, NAT per AZ, endpoints, protected data, WAF) at smaller SIZE,
# so failover, canaries and restore drills behave as they will in prod. Only sizes and
# thresholds differ from prod.tfvars.
environment       = "staging"
region            = "us-east-1"
azs               = ["us-east-1a", "us-east-1b"]
github_repository = "Rishav-R03/DocIntel"
vpc_cidr          = "10.41.0.0/16"

single_nat_gateway         = false
enable_interface_endpoints = true
db_instance_class          = "db.t4g.small"
db_multi_az                = true
db_backup_retention_days   = 7
protect_data               = true
worker_capacity_provider   = "FARGATE_SPOT"
api_capacity               = { min = 2, max = 4 }
worker_capacity            = { min = 1, max = 4 }

# domain_name    = "api.staging.example.com"
# hosted_zone_id = "Z0123456789ABCDEFGHIJ"
waf_rate_limit_per_5min = 2000

tracing_sample_ratio       = 1.0
canary_bake_minutes        = 10
snapshot_before_migrations = true

daily_cost_alarm_usd = 10
monthly_budget_usd   = 250
# alarm_email = "oncall@example.com"
