"""Builds the production extraction pipeline from settings (used by the API and the worker)."""

import structlog
from google import genai

from docintel.extraction.gemini_client import GeminiClient, create_genai_client
from docintel.extraction.pipeline import ExtractionPipeline
from docintel.extraction.resilience import RetryPolicy
from docintel.extraction.stub import StubGeminiClient
from docintel.settings import Settings

log = structlog.get_logger(__name__)


def create_client(settings: Settings) -> genai.Client | None:
    """The SDK client, or None when there is nothing to call (no key, or the load-test stub)."""
    if settings.gemini_stub or settings.gemini_api_key is None:
        return None
    return create_genai_client(settings.gemini_api_key.get_secret_value())


def pipeline_available(settings: Settings, client: genai.Client | None) -> bool:
    return settings.gemini_stub or client is not None


def build_pipeline(
    settings: Settings, client: genai.Client | None, *, max_attempts: int | None = None
) -> ExtractionPipeline:
    """``max_attempts`` is the per-model retry budget: the sync API's default is small (a client is
    waiting); the async worker passes a larger one (it can afford patience)."""
    attempts = max_attempts or settings.retry_max_attempts_sync
    gemini: GeminiClient | StubGeminiClient
    if settings.gemini_stub:
        log.warning(
            "gemini_stub_enabled",
            detail="model calls are simulated; results are placeholders (load testing only)",
            latency_ms=settings.gemini_stub_latency_ms,
            error_rate=settings.gemini_stub_error_rate,
            outage_s=settings.gemini_stub_outage_s,
        )
        gemini = StubGeminiClient(
            model=settings.gemini_model,
            latency_ms=settings.gemini_stub_latency_ms,
            error_rate=settings.gemini_stub_error_rate,
            outage_s=settings.gemini_stub_outage_s,
        )
    elif client is None:
        raise ValueError("a genai client is required unless gemini_stub is enabled")
    else:
        gemini = GeminiClient(
            client,
            model=settings.gemini_model,
            timeout_s=settings.gemini_timeout_s,
            inline_max_bytes=settings.gemini_inline_max_bytes,
        )
    fallback = settings.gemini_fallback_model or None  # "" disables failover
    if fallback == settings.gemini_model:
        fallback = None
    # With a fallback available, give the primary fewer tries: during a provider brown-out, failing
    # over quickly beats burning the deadline (and free-tier quota) on an overloaded model.
    primary_attempts = settings.gemini_fallback_after_attempts if fallback else attempts
    return ExtractionPipeline(
        gemini,  # type: ignore[arg-type]  # the stub duck-types GeminiClient.generate
        retry_policy=RetryPolicy(max_attempts=primary_attempts),
        fallback_model=fallback,
        fallback_policy=RetryPolicy(max_attempts=attempts),
        low_confidence_threshold=settings.confidence_threshold,
    )
