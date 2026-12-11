"""Circuit breaker for model calls (NFR-04, implementation.md §4.10.3).

One breaker per *model*, per process. Combined with failover, an open primary means requests go
straight to the fallback instead of spending attempts (and quota) on a model already known to be
down; when every model is open, callers fail fast and the worker stops pulling jobs.

    CLOSED --(>= min_calls in window and >= failure_ratio failed, OR consecutive failures)--> OPEN
    OPEN --(open_s elapsed)--> HALF_OPEN: at most `probes` concurrent trial calls
    HALF_OPEN --(probes all succeed)--> CLOSED;  --(any probe fails)--> OPEN

Only *availability* failures count (429 / 5xx / timeouts). A 400 or an invalid answer means the
provider is up; it counts as a success for breaker purposes. Per-process state is a deliberate v1
trade-off: no shared store to depend on, at the cost of each task learning independently.

Single event loop, no awaits inside methods: no locking needed.
"""

import time
from collections import deque
from collections.abc import Callable
from enum import StrEnum

import structlog

log = structlog.get_logger(__name__)


class BreakerState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitOpenError(Exception):
    def __init__(self, name: str, retry_after_s: float) -> None:
        super().__init__(f"circuit {name!r} is open")
        self.name = name
        self.retry_after_s = retry_after_s


class CircuitBreaker:
    def __init__(
        self,
        name: str,
        *,
        window_s: float = 30.0,
        min_calls: int = 10,
        failure_ratio: float = 0.5,
        consecutive_failures: int = 5,
        open_s: float = 30.0,
        probes: int = 3,
        clock: Callable[[], float] = time.monotonic,
        on_change: Callable[[str, BreakerState], None] | None = None,
    ) -> None:
        self.name = name
        self._window_s = window_s
        self._min_calls = min_calls
        self._failure_ratio = failure_ratio
        self._consecutive_limit = consecutive_failures
        self._open_s = open_s
        self._probes = probes
        self._clock = clock
        self._on_change = on_change
        self._state = BreakerState.CLOSED
        self._calls: deque[tuple[float, bool]] = deque()  # (time, failed)
        self._consecutive = 0
        self._opened_at = 0.0
        self._probes_in_flight = 0
        self._probe_successes = 0

    # ------------------------------------------------------------------ queries
    @property
    def state(self) -> BreakerState:
        if self._state is BreakerState.OPEN and self._clock() - self._opened_at >= self._open_s:
            return BreakerState.HALF_OPEN  # becomes real on the next before_call()
        return self._state

    def blocked_for(self) -> float:
        """Seconds until a call could be attempted (0 when allowed now)."""
        if self._state is BreakerState.OPEN:
            return max(0.0, self._open_s - (self._clock() - self._opened_at))
        if self._state is BreakerState.HALF_OPEN and self._probes_in_flight >= self._probes:
            return 1.0
        return 0.0

    # ------------------------------------------------------------------ call protocol
    def before_call(self) -> None:
        """Raise ``CircuitOpenError`` if the call must not be made; otherwise admit it."""
        if self._state is BreakerState.OPEN:
            if self._clock() - self._opened_at < self._open_s:
                raise CircuitOpenError(self.name, self.blocked_for())
            self._transition(BreakerState.HALF_OPEN)
            self._probes_in_flight = 0
            self._probe_successes = 0
        if self._state is BreakerState.HALF_OPEN:
            if self._probes_in_flight >= self._probes:
                raise CircuitOpenError(self.name, 1.0)
            self._probes_in_flight += 1

    def record(self, outcome: str) -> None:
        """``outcome``: "success", "failure" (availability), or "abandoned" (cancelled)."""
        if self._state is BreakerState.HALF_OPEN:
            self._probes_in_flight = max(0, self._probes_in_flight - 1)
            if outcome == "failure":
                self._open()
            elif outcome == "success":
                self._probe_successes += 1
                if self._probe_successes >= self._probes:
                    self._reset()
            return
        if outcome == "abandoned":
            return
        now = self._clock()
        failed = outcome == "failure"
        self._calls.append((now, failed))
        while self._calls and now - self._calls[0][0] > self._window_s:
            self._calls.popleft()
        self._consecutive = self._consecutive + 1 if failed else 0
        if self._state is BreakerState.CLOSED and failed and self._should_open():
            self._open()

    # ------------------------------------------------------------------ internals
    def _should_open(self) -> bool:
        if self._consecutive >= self._consecutive_limit:
            return True
        total = len(self._calls)
        failures = sum(1 for _, f in self._calls if f)
        return total >= self._min_calls and failures / total >= self._failure_ratio

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._probes_in_flight = 0
        self._transition(BreakerState.OPEN)

    def _reset(self) -> None:
        self._calls.clear()
        self._consecutive = 0
        self._transition(BreakerState.CLOSED)

    def _transition(self, new: BreakerState) -> None:
        if new is self._state:
            return
        old, self._state = self._state, new
        log.warning("circuit_state_changed", circuit=self.name, old=old.value, new=new.value)
        if self._on_change is not None:
            self._on_change(self.name, new)
