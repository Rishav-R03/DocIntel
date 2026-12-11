"""Business metrics via CloudWatch Embedded Metric Format (EMF).

An EMF record is just a JSON log line with an ``_aws`` block; CloudWatch Logs extracts the named
fields as metrics. No agent, no PutMetricData calls, no extra network hop on the request path. The
JSON log stream we already ship (structlog -> stdout -> awslogs) carries it.

Metrics are emitted when a model attempt *happens*, not when it is persisted, so cost and token
usage stay visible even while the database is down.

Dimensions are deliberately low-cardinality (environment, model, schema, outcome). Never a job id:
every distinct dimension value is a separate CloudWatch metric, billed as such.
"""

import time
from decimal import Decimal

import structlog

NAMESPACE = "DocIntel"

log = structlog.get_logger("docintel.metrics")

_state = {"enabled": False, "env": "local"}


def configure_metrics(*, enabled: bool, env: str) -> None:
    """Enabled with JSON logs: EMF is only meaningful as one JSON object per line."""
    _state["enabled"] = enabled
    _state["env"] = env


def emit_model_attempt(
    *,
    model: str,
    schema_id: str,
    outcome: str,
    latency_ms: int,
    input_tokens: int | None,
    output_tokens: int | None,
    thought_tokens: int | None,
    cost_usd: Decimal | None,
) -> None:
    if not _state["enabled"]:
        return
    log.info(
        "model_attempt_metrics",
        _aws={
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": NAMESPACE,
                    "Dimensions": [["Env", "Model", "SchemaId"], ["Env", "Outcome"], ["Env"]],
                    "Metrics": [
                        {"Name": "ModelCalls", "Unit": "Count"},
                        {"Name": "ModelLatency", "Unit": "Milliseconds"},
                        {"Name": "InputTokens", "Unit": "Count"},
                        {"Name": "OutputTokens", "Unit": "Count"},
                        {"Name": "ThinkingTokens", "Unit": "Count"},
                        {"Name": "CostUSD", "Unit": "None"},
                    ],
                }
            ],
        },
        Env=_state["env"],
        Model=model,
        SchemaId=schema_id,
        Outcome=outcome,
        ModelCalls=1,
        ModelLatency=latency_ms,
        InputTokens=input_tokens or 0,
        OutputTokens=output_tokens or 0,
        ThinkingTokens=thought_tokens or 0,
        CostUSD=float(cost_usd or 0),
    )


def emit_circuit_state(model: str, state: object) -> None:
    """``CircuitOpen`` = 1 while a model's breaker is OPEN, 0 otherwise (alarmed in Terraform)."""
    if not _state["enabled"]:
        return
    log.info(
        "circuit_state_metrics",
        _aws={
            "Timestamp": int(time.time() * 1000),
            "CloudWatchMetrics": [
                {
                    "Namespace": NAMESPACE,
                    "Dimensions": [["Env", "Model"], ["Env"]],
                    "Metrics": [{"Name": "CircuitOpen", "Unit": "Count"}],
                }
            ],
        },
        Env=_state["env"],
        Model=model,
        CircuitOpen=1 if str(state) == "OPEN" else 0,
    )
