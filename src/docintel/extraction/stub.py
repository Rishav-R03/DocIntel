"""A stand-in for ``GeminiClient`` for capacity tests (implementation.md §7.5).

Load tests need full volume without paying for (or being rate-limited by) the real provider, so
``DOCINTEL_GEMINI_STUB=true`` swaps the model call for this: it sleeps for a realistic, jittered
latency and returns JSON synthesised from the request's response schema. Everything around the
call (upload, staging, queueing, validation, persistence, SSE, retries) is the real code path.

Refused in prod by ``Settings``; logged loudly at startup wherever it is on. Real-Gemini latency
and accuracy are measured separately, at controlled volume (scripts/eval_golden.py).
"""

import asyncio
import json
import random
import time
from typing import Any

from docintel.extraction.gemini_client import GeminiCallError, GeminiResponse, GeminiUsage

# Token counts of a typical 3-page invoice (live runs, Phase 3): keeps cost metrics plausible.
_USAGE = GeminiUsage(
    input_tokens=1_850, output_tokens=650, thought_tokens=0, cached_tokens=0, total_tokens=2_500
)


def synthesise(schema: dict[str, Any], defs: dict[str, Any] | None = None, name: str = "") -> Any:
    """A minimal instance of ``schema`` that the wire model accepts. Field values are type-correct
    placeholders (dates parse, currencies are ISO codes) so validation does real work."""
    defs = schema.get("$defs", defs) or {}
    if "$ref" in schema:
        return synthesise(defs[schema["$ref"].rsplit("/", 1)[-1]], defs, name)
    for key in ("anyOf", "oneOf"):
        if key in schema:  # prefer the non-null branch: emptier output is a less honest load
            options = [s for s in schema[key] if s.get("type") != "null"] or schema[key]
            return synthesise(options[0], defs, name)
    kind = schema.get("type")
    if kind == "object" or "properties" in schema:
        props: dict[str, Any] = schema.get("properties", {})
        hint = f"{name} {schema.get('description', '')}"
        return {
            key: synthesise(sub, defs, key if key != "value" else hint)
            for key, sub in props.items()
        }
    if kind == "array":
        return [synthesise(schema.get("items", {}), defs, name)] if schema.get("items") else []
    if kind in ("number", "integer"):
        if name in ("confidence", "document_validity_score"):
            return 0.95
        if name == "page":
            return 1
        return 100 if kind == "integer" else 100.0
    if kind == "boolean":
        return False
    if kind == "string":
        if "enum" in schema:
            return schema["enum"][0]
        hint = f"{name} {schema.get('description', '')}".lower()
        if "yyyy-mm-dd" in hint or "date" in hint:
            return "2026-01-15"
        if "4217" in hint or "currency" in hint:
            return "USD"
        return "STUB"
    return None


class StubGeminiClient:
    """Duck-types ``GeminiClient.generate``. ``latency_ms`` is the median; jitter is log-normal
    (long right tail, like the real API). ``error_rate`` injects retryable 503s. ``outage_s``
    fails every call for that long after construction, then recovers on its own: an outage
    drill (doc/runbooks/gemini-outage.md) without restarting, which would reset the breakers."""

    def __init__(
        self,
        *,
        model: str,
        latency_ms: int,
        error_rate: float = 0.0,
        outage_s: float = 0.0,
        seed: int | None = None,
    ) -> None:
        self.model = model
        self._latency_s = latency_ms / 1000
        self._error_rate = error_rate
        self._outage_until = time.monotonic() + outage_s
        self._rng = random.Random(seed)  # noqa: S311 - load simulation, not security

    async def generate(
        self,
        *,
        document: bytes,
        mime_type: str,
        system_instruction: str,
        prompt: str,
        json_schema: dict[str, Any],
        thinking_level: str,
        max_output_tokens: int,
        timeout_s: float | None = None,
        model: str | None = None,
    ) -> GeminiResponse:
        start = time.perf_counter()
        if time.monotonic() < self._outage_until:
            await asyncio.sleep(0.2)  # a provider erroring fast, as in a real 503 storm
            raise GeminiCallError(
                "stub outage",
                retryable=True,
                http_status=503,
                error_type="StubOutage",
                latency_ms=_ms(start),
            )
        delay = self._latency_s * self._rng.lognormvariate(0, 0.35) if self._latency_s else 0.0
        if timeout_s is not None and delay > timeout_s:
            await asyncio.sleep(timeout_s)
            raise GeminiCallError(
                "stub timeout",
                retryable=True,
                http_status=None,
                error_type="TimeoutError",
                latency_ms=_ms(start),
            )
        await asyncio.sleep(delay)
        if self._error_rate and self._rng.random() < self._error_rate:
            raise GeminiCallError(
                "stub 503",
                retryable=True,
                http_status=503,
                error_type="StubUnavailable",
                latency_ms=_ms(start),
            )
        return GeminiResponse(
            text=json.dumps(synthesise(json_schema)),
            status="completed",
            usage=_USAGE,
            latency_ms=_ms(start),
            input_mode="INLINE",
            model=model or self.model,
        )


def _ms(start: float) -> int:
    return int((time.perf_counter() - start) * 1000)
