"""Circuit breaker for MCP server calls.

A server that keeps failing should stop receiving calls for a cooldown period
instead of blocking every request on a dead transport. The breaker is
thread-safe and takes an injectable clock for tests.
"""

from __future__ import annotations

import threading
import time
from typing import Callable


class MCPCircuitOpenError(RuntimeError):
    """The MCP server is failing; calls are short-circuited."""


class CircuitBreaker:
    """Closed -> open after N failures; half-open probe after a cooldown."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self.failure_threshold = int(failure_threshold)
        self.recovery_timeout = float(recovery_timeout)
        self._clock = clock
        self._lock = threading.RLock()
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open = False

    @property
    def state(self) -> str:
        with self._lock:
            if self._opened_at is None:
                return "closed"
            if self._clock() - self._opened_at >= self.recovery_timeout:
                return "half_open"
            return "open"

    def allow(self) -> bool:
        """True when a call may proceed (closed, or the single half-open probe)."""
        with self._lock:
            state = self.state
            if state == "open":
                return False
            if state == "half_open":
                if self._half_open:
                    return False
                self._half_open = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._half_open = False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._half_open:
                # The half-open probe failed: re-open for a fresh cooldown
                # instead of staying half-open (and locked out) forever.
                self._opened_at = self._clock()
                self._half_open = False
            elif self._opened_at is None and self._failures >= self.failure_threshold:
                self._opened_at = self._clock()

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "state": self.state,
                "failures": self._failures,
                "failure_threshold": self.failure_threshold,
                "recovery_timeout": self.recovery_timeout,
            }
