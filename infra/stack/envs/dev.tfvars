# dev: cheapest configuration that still exercises every code path (canary deploys, tracing,
# autoscaling). Single AZ egress, Spot workers, no data protection.
environment       = "dev"
region            = "us-east-1"
azs               = ["us-east-1a", "us-east-1b"]
github_repository = "Rishav-R03/DocIntel"
vpc_cidr          = "10.40.0.0/16"

single_nat_gateway         = true
enable_interface_endpoints = false
db_instance_class          = "db.t4g.micro"
db_multi_az                = false
db_backup_retention_days   = 1
protect_data               = false
worker_capacity_provider   = "FARGATE_SPOT"
api_capacity               = { min = 1, max = 2 }
worker_capacity            = { min = 1, max = 2 }

# certificate_arn = "arn:aws:acm:us-east-1:<account>:certificate/<id>"  # or domain_name + hosted_zone_id
waf_rate_limit_per_5min = null

tracing_sample_ratio       = 1.0 # keep every trace: low volume, and it's where we debug
canary_bake_minutes        = 2   # fast feedback; the mechanism matters here, not the soak
snapshot_before_migrations = false

daily_cost_alarm_usd = 5
monthly_budget_usd   = 120
# alarm_email = "oncall@example.com"
