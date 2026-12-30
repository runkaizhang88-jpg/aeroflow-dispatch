"""
External provider resilience primitives: Singleflight coalescing, Circuit Breaker,
and Token-Bucket Rate Limiter.

Protects upstream aviation feeds (NOAA AWC, Open-Meteo, OurAirports, FAA NOTAM) against
concurrent What-If request storms, cascading timeouts, and API rate-limit bans.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, Optional, TypeVar

T = TypeVar("T")


class CircuitOpenError(RuntimeError):
    """Raised immediately when an external provider circuit breaker is OPEN."""


class RateLimitExceededError(RuntimeError):
    """Raised when local provider rate-limit budget is exhausted."""


class SingleflightGroup:
    """Coalesce concurrent identical upstream fetches into a single in-flight call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: Dict[str, "_Flight"] = {}
        self.coalesced_count: int = 0
        self.executed_count: int = 0

    def do(self, key: str, fn: Callable[[], T]) -> T:
        with self._lock:
            flight = self._inflight.get(key)
            if flight is not None:
                self.coalesced_count += 1
                is_owner = False
            else:
                flight = _Flight()
                self._inflight[key] = flight
                self.executed_count += 1
                is_owner = True

        if not is_owner:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.result  # type: ignore[return-value]

        try:
            flight.result = fn()
            return flight.result  # type: ignore[return-value]
        except Exception as exc:
            flight.error = exc
            raise
        finally:
            flight.event.set()
            with self._lock:
                self._inflight.pop(key, None)


class _Flight:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: Optional[Exception] = None


@dataclass
class CircuitBreaker:
    """Sliding failure threshold circuit breaker with HALF_OPEN recovery probe."""

    name: str
    failure_threshold: int = 3
    recovery_timeout_sec: float = 45.0
    _state: str = field(default="CLOSED", init=False)
    _failures: int = field(default=0, init=False)
    _opened_at: float = field(default=0.0, init=False)
    _total_calls: int = field(default=0, init=False)
    _total_failures: int = field(default=0, init=False)
    _short_circuits: int = field(default=0, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def state(self) -> str:
        with self._lock:
            if self._state == "OPEN" and (time.monotonic() - self._opened_at) >= self.recovery_timeout_sec:
                self._state = "HALF_OPEN"
            return self._state

    def call(self, fn: Callable[[], T]) -> T:
        with self._lock:
            if self._state == "OPEN":
                if (time.monotonic() - self._opened_at) >= self.recovery_timeout_sec:
                    self._state = "HALF_OPEN"
                else:
                    self._short_circuits += 1
                    rem = max(0.0, self.recovery_timeout_sec - (time.monotonic() - self._opened_at))
                    raise CircuitOpenError(f"Circuit '{self.name}' is OPEN (retry in {rem:.0f}s)")
            self._total_calls += 1

        try:
            result = fn()
        except Exception:
            with self._lock:
                self._failures += 1
                self._total_failures += 1
                if self._failures >= self.failure_threshold or self._state == "HALF_OPEN":
                    self._state = "OPEN"
                    self._opened_at = time.monotonic()
            raise

        with self._lock:
            self._failures = 0
            self._state = "CLOSED"
        return result

    def reset(self) -> None:
        with self._lock:
            self._state = "CLOSED"
            self._failures = 0
            self._opened_at = 0.0

    def snapshot(self) -> Dict[str, Any]:
        st = self.state()
        with self._lock:
            return {
                "name": self.name,
                "state": st,
                "consecutive_failures": self._failures,
                "failure_threshold": self.failure_threshold,
                "total_calls": self._total_calls,
                "total_failures": self._total_failures,
                "short_circuits": self._short_circuits,
            }


class TokenBucketRateLimiter:
    """Thread-safe token bucket limiter respecting upstream per-minute quotas."""

    def __init__(self, name: str, capacity: int, refill_per_sec: float) -> None:
        self.name = name
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._tokens = float(capacity)
        self._last_ts = time.monotonic()
        self._lock = threading.Lock()
        self.rejected_count = 0

    def acquire(self, cost: float = 1.0) -> None:
        with self._lock:
            now = time.monotonic()
            elapsed = max(0.0, now - self._last_ts)
            self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_sec)
            self._last_ts = now
            if self._tokens < cost:
                self.rejected_count += 1
                raise RateLimitExceededError(
                    f"Provider '{self.name}' local rate-limit budget exhausted ({self.capacity:.0f} burst cap)."
                )
            self._tokens -= cost

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            avail = min(self.capacity, self._tokens + max(0.0, now - self._last_ts) * self.refill_per_sec)
            return {
                "name": self.name,
                "available_tokens": round(avail, 1),
                "capacity": int(self.capacity),
                "rejected_count": self.rejected_count,
            }


class ProviderGuard:
    """Composite Singleflight + RateLimiter + CircuitBreaker guard per external provider."""

    def __init__(
        self,
        name: str,
        *,
        rate_capacity: int = 60,
        refill_per_sec: float = 1.0,
        failure_threshold: int = 3,
        recovery_timeout_sec: float = 45.0,
    ) -> None:
        self.name = name
        self.singleflight = SingleflightGroup()
        self.limiter = TokenBucketRateLimiter(name, capacity=rate_capacity, refill_per_sec=refill_per_sec)
        self.breaker = CircuitBreaker(
            name=name,
            failure_threshold=failure_threshold,
            recovery_timeout_sec=recovery_timeout_sec,
        )

    def execute(self, flight_key: str, fn: Callable[[], T]) -> T:
        from aeroflow.adapters.distributed_cache import DISTRIBUTED_COORDINATOR

        def _guarded() -> T:
            if not DISTRIBUTED_COORDINATOR.check_rate_limit(self.name, int(self.limiter.capacity), window_sec=60):
                self.limiter.rejected_count += 1
                raise RateLimitExceededError(
                    f"Provider '{self.name}' distributed rate-limit budget exhausted ({int(self.limiter.capacity)}/min)."
                )
            self.limiter.acquire(1.0)
            return self.breaker.call(fn)

        return self.singleflight.do(flight_key, _guarded)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "provider": self.name,
            "breaker": self.breaker.snapshot(),
            "rate_limiter": self.limiter.snapshot(),
            "singleflight": {
                "executed": self.singleflight.executed_count,
                "coalesced": self.singleflight.coalesced_count,
            },
        }


# Global shared guards per external aviation provider (NOAA <= 100 req/min cap -> 60/min safety margin)
NOAA_GUARD = ProviderGuard("noaa_awc", rate_capacity=60, refill_per_sec=1.0, failure_threshold=3, recovery_timeout_sec=45.0)
OPEN_METEO_GUARD = ProviderGuard("open_meteo_gfs", rate_capacity=40, refill_per_sec=0.5, failure_threshold=3, recovery_timeout_sec=60.0)
OURAIRPORTS_GUARD = ProviderGuard("ourairports", rate_capacity=10, refill_per_sec=0.1, failure_threshold=2, recovery_timeout_sec=60.0)
NOTAM_GUARD = ProviderGuard("notam_api", rate_capacity=30, refill_per_sec=0.5, failure_threshold=3, recovery_timeout_sec=45.0)

ALL_GUARDS = {
    "noaa_awc": NOAA_GUARD,
    "open_meteo_gfs": OPEN_METEO_GUARD,
    "ourairports": OURAIRPORTS_GUARD,
    "notam_api": NOTAM_GUARD,
}


def get_resilience_telemetry() -> Dict[str, Any]:
    from aeroflow.adapters.distributed_cache import DISTRIBUTED_COORDINATOR

    data = {k: g.snapshot() for k, g in ALL_GUARDS.items()}
    data["_coordination"] = DISTRIBUTED_COORDINATOR.snapshot()
    return data

