"""The load-test stub (extraction/stub.py): schema-valid output, real pipeline path, guard rails."""

import time
from typing import Any

import pytest
from pydantic import ValidationError

from docintel.extraction.factory import build_pipeline, create_client, pipeline_available
from docintel.extraction.gemini_client import GeminiCallError
from docintel.extraction.pipeline import Attempt
from docintel.extraction.stub import StubGeminiClient, synthesise
from docintel.schemas.registry import REGISTRY, get_schema
from tests.conftest import make_settings


@pytest.mark.parametrize("schema_id", sorted(REGISTRY))
def test_synthesised_output_validates_against_every_wire_model(schema_id: str) -> None:
    spec = get_schema(schema_id)
    wire = spec.wire_model.model_validate(synthesise(spec.json_schema))
    domain, warnings = spec.to_domain(wire)
    # Type-correct placeholders: dates and currency codes parse, so validation does real work.
    assert not [w for w in warnings if w.code == "UNPARSEABLE_VALUE" and "date" in (w.field or "")]
    assert domain is not None


def test_synthesise_resolves_refs_and_prefers_non_null_branches() -> None:
    schema: dict[str, Any] = {
        "$defs": {"Cell": {"type": "object", "properties": {"value": {"type": "integer"}}}},
        "type": "object",
        "properties": {
            "cell": {"$ref": "#/$defs/Cell"},
            "maybe": {"anyOf": [{"type": "null"}, {"type": "string"}]},
            "kind": {"type": "string", "enum": ["a", "b"]},
            "flag": {"type": "boolean"},
            "items": {"type": "array"},
        },
    }
    assert synthesise(schema) == {
        "cell": {"value": 100},
        "maybe": "STUB",
        "kind": "a",
        "flag": False,
        "items": [],
    }


async def test_stub_runs_through_the_real_pipeline() -> None:
    settings = make_settings(gemini_stub=True, gemini_stub_latency_ms=0)
    pipeline = build_pipeline(settings, None)
    attempts: list[Attempt] = []
    outcome = await pipeline.run(
        document=b"%PDF-1.7",
        mime_type="application/pdf",
        spec=get_schema("invoice.v1"),
        deadline=time.monotonic() + 5,
        attempts=attempts,
    )
    assert outcome.data["currency"]["value"] == "USD"
    assert outcome.data["invoice_date"]["value"] == "2026-01-15"
    assert [a.outcome for a in attempts] == ["SUCCESS"]
    assert outcome.input_tokens == 1_850  # plausible usage keeps cost metrics meaningful
    assert outcome.cost_usd > 0


async def test_stub_injects_retryable_errors_and_respects_timeouts() -> None:
    failing = StubGeminiClient(model="m", latency_ms=0, error_rate=1.0, seed=1)
    with pytest.raises(GeminiCallError) as err:
        await failing.generate(**_request())
    assert err.value.retryable
    assert err.value.http_status == 503

    slow = StubGeminiClient(model="m", latency_ms=5_000, seed=1)
    with pytest.raises(GeminiCallError) as timeout:
        await slow.generate(**_request(), timeout_s=0.01)
    assert timeout.value.error_type == "TimeoutError"


async def test_stub_outage_window_fails_every_call_then_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = StubGeminiClient(model="m", latency_ms=0, outage_s=60)
    monkeypatch.setattr("docintel.extraction.stub.asyncio.sleep", _no_sleep)
    with pytest.raises(GeminiCallError) as err:
        await stub.generate(**_request())
    assert err.value.error_type == "StubOutage"
    assert err.value.retryable
    stub._outage_until = 0  # the window has passed
    assert (await stub.generate(**_request())).status == "completed"


async def _no_sleep(_: float) -> None:
    return None


def test_stub_needs_no_api_key_and_creates_no_sdk_client() -> None:
    settings = make_settings(gemini_stub=True, gemini_api_key="real-key-unused")
    assert create_client(settings) is None
    assert pipeline_available(settings, None)
    assert not pipeline_available(make_settings(), None)
    with pytest.raises(ValueError, match="genai client is required"):
        build_pipeline(make_settings(), None)


def test_stub_is_refused_in_prod() -> None:
    with pytest.raises(ValidationError, match="refused in prod"):
        make_settings(
            env="prod",
            gemini_stub=True,
            db_ssl_mode="require",
            s3_kms_key_id="k",
            gemini_api_key="x",
        )
    # ... but allowed in staging, where §7.5 runs full-volume tests against a stub.
    assert make_settings(
        env="staging",
        gemini_stub=True,
        db_ssl_mode="require",
        s3_kms_key_id="k",
        gemini_api_key="x",
    ).gemini_stub


def _request() -> dict[str, Any]:
    return {
        "document": b"x",
        "mime_type": "image/png",
        "system_instruction": "s",
        "prompt": "p",
        "json_schema": {"type": "object", "properties": {}},
        "thinking_level": "low",
        "max_output_tokens": 10,
    }
