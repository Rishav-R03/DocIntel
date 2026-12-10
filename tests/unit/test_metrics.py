import json
import time
from decimal import Decimal

import pytest

from docintel.logging import configure_logging
from docintel.schemas.registry import get_schema
from tests.conftest import make_settings
from tests.fakes import ScriptedGemini, call_error, invoice_payload, pipeline_with, response


def _emf_lines(out: str) -> list[dict]:  # type: ignore[type-arg]
    return [
        r
        for r in (json.loads(line) for line in out.splitlines() if line.startswith("{"))
        if "_aws" in r
    ]


async def test_every_model_attempt_emits_an_emf_record(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(make_settings(log_json=True, env="local"))
    gemini = ScriptedGemini(call_error(503), response(invoice_payload()))
    await pipeline_with(gemini).run(
        document=b"%PDF-",
        mime_type="application/pdf",
        spec=get_schema("invoice.v1"),
        deadline=time.monotonic() + 30,
        attempts=[],
    )
    records = _emf_lines(capsys.readouterr().out)
    assert [r["Outcome"] for r in records] == ["RETRYABLE_ERROR", "SUCCESS"]
    success = records[-1]
    directive = success["_aws"]["CloudWatchMetrics"][0]
    assert directive["Namespace"] == "DocIntel"
    # Every dimension and metric named in the directive must be a top-level field (EMF rule).
    for dims in directive["Dimensions"]:
        assert all(isinstance(success[d], str) for d in dims)
    for metric in directive["Metrics"]:
        assert metric["Name"] in success
    assert (success["Model"], success["SchemaId"]) == ("gemini-3.8-flash", "invoice.v1")
    assert success["InputTokens"] == 2000
    assert Decimal(str(success["CostUSD"])) > 0
    assert "job_id" not in directive["Dimensions"][0]  # never a high-cardinality dimension


async def test_emf_is_off_with_console_logs(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging(make_settings(log_json=False))
    await pipeline_with(ScriptedGemini(response(invoice_payload()))).run(
        document=b"%PDF-",
        mime_type="application/pdf",
        spec=get_schema("invoice.v1"),
        deadline=time.monotonic() + 30,
        attempts=[],
    )
    assert "_aws" not in capsys.readouterr().out
