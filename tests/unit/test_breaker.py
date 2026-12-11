import time

import pytest

from docintel.domain.errors import UpstreamUnavailableError
from docintel.extraction.breaker import BreakerState, CircuitBreaker, CircuitOpenError
from docintel.extraction.pipeline import Attempt
from docintel.schemas.registry import get_schema
from tests.fakes import ScriptedGemini, call_error, invoice_payload, pipeline_with, response


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _breaker(clock: Clock, **kw: object) -> CircuitBreaker:
    return CircuitBreaker("m", clock=clock, **kw)  # type: ignore[arg-type]


def _fail(b: CircuitBreaker, n: int) -> None:
    for _ in range(n):
        b.before_call()
        b.record("failure")


def test_opens_after_consecutive_failures_and_blocks_calls() -> None:
    clock = Clock()
    b = _breaker(clock)
    _fail(b, 4)
    assert b.state is BreakerState.CLOSED
    _fail(b, 1)  # 5th consecutive
    assert b.state is BreakerState.OPEN
    with pytest.raises(CircuitOpenError) as exc:
        b.before_call()
    assert exc.value.retry_after_s == pytest.approx(30)


def test_opens_on_failure_ratio_even_without_a_streak() -> None:
    clock = Clock()
    b = _breaker(clock)
    for i in range(10):  # alternate: never 5 in a row, but 50 % of >= 10 calls
        b.before_call()
        b.record("failure" if i % 2 else "success")
    assert b.state is BreakerState.OPEN


def test_old_calls_leave_the_window() -> None:
    clock = Clock()
    b = _breaker(clock, consecutive_failures=99)
    for _ in range(9):
        b.before_call()
        b.record("failure")
    clock.now += 31  # those 9 failures age out of the 30 s window
    b.before_call()
    b.record("failure")
    assert b.state is BreakerState.CLOSED


def test_half_open_admits_limited_probes_then_closes() -> None:
    clock = Clock()
    b = _breaker(clock)
    _fail(b, 5)
    clock.now += 30
    assert b.state is BreakerState.HALF_OPEN
    for _ in range(3):
        b.before_call()
    with pytest.raises(CircuitOpenError):
        b.before_call()  # 4th concurrent probe refused
    for _ in range(3):
        b.record("success")
    assert b.state is BreakerState.CLOSED


def test_failed_probe_reopens() -> None:
    clock = Clock()
    b = _breaker(clock)
    _fail(b, 5)
    clock.now += 30
    b.before_call()
    b.record("failure")
    assert b.state is BreakerState.OPEN
    assert b.blocked_for() == pytest.approx(30)


def test_abandoned_probe_frees_its_slot() -> None:
    clock = Clock()
    b = _breaker(clock, probes=1)
    _fail(b, 5)
    clock.now += 30
    b.before_call()
    b.record("abandoned")  # cancelled request: not evidence either way
    b.before_call()  # slot available again


# ----------------------------------------------------------------------------- with the pipeline
INVOICE = get_schema("invoice.v1")
FALLBACK = "gemini-3.5-flash-lite"


async def _run(pipeline, gemini) -> list[Attempt]:  # type: ignore[no-untyped-def]
    attempts: list[Attempt] = []
    await pipeline.run(
        document=b"%PDF-",
        mime_type="application/pdf",
        spec=INVOICE,
        deadline=time.monotonic() + 30,
        attempts=attempts,
    )
    return attempts


async def test_open_primary_is_skipped_without_spending_an_attempt() -> None:
    gemini = ScriptedGemini(response(invoice_payload()))
    pipeline = pipeline_with(gemini, fallback=FALLBACK)
    _fail(pipeline.breakers["gemini-3.8-flash"], 5)
    attempts = await _run(pipeline, gemini)
    assert [c["model"] for c in gemini.calls] == [FALLBACK]  # straight to the fallback
    assert [a.model for a in attempts] == [FALLBACK]


async def test_all_circuits_open_fails_fast_and_reports_blocked() -> None:
    gemini = ScriptedGemini()
    pipeline = pipeline_with(gemini, fallback=FALLBACK)
    for b in pipeline.breakers.values():
        _fail(b, 5)
    assert pipeline.blocked_for() > 0  # the worker uses this to pause intake
    with pytest.raises(UpstreamUnavailableError, match="circuit open"):
        await _run(pipeline, gemini)
    assert gemini.calls == []


async def test_repeated_outage_trips_primary_across_requests() -> None:
    script = []
    for _ in range(3):  # each request: 3 primary 503s, then the fallback answers
        script += [call_error(503)] * 3 + [response(invoice_payload())]
    gemini = ScriptedGemini(*script)
    pipeline = pipeline_with(gemini, fallback=FALLBACK)
    await _run(pipeline, gemini)
    await _run(pipeline, gemini)  # 6 consecutive primary failures: breaker now open
    assert pipeline.breakers["gemini-3.8-flash"].state is BreakerState.OPEN
    before = len(gemini.calls)
    gemini.script = [response(invoice_payload())]
    await _run(pipeline, gemini)
    assert [c["model"] for c in gemini.calls[before:]] == [FALLBACK]


async def test_bad_request_does_not_trip_the_breaker() -> None:
    gemini = ScriptedGemini(*(call_error(400, retryable=False) for _ in range(6)))
    pipeline = pipeline_with(gemini, fallback=FALLBACK)
    for _ in range(6):
        with pytest.raises(Exception, match="rejected"):
            await _run(pipeline, gemini)
    assert pipeline.breakers["gemini-3.8-flash"].state is BreakerState.CLOSED
