"""Circuit breaker por provedor com recuperação automática e relógio injetável."""
from __future__ import annotations

from datetime import datetime, timedelta
from enum import Enum
from typing import Optional

from ..quota.clock import Clock, SystemClock


class CircuitState(str, Enum):
    CLOSED = "fechado"
    HALF_OPEN = "meio-aberto"
    OPEN = "aberto"


class CircuitBreaker:
    """Protege chamadas contra provedores instáveis ou fora do ar."""

    def __init__(
        self,
        failure_threshold: int = 3,
        recovery_seconds: float = 60.0,
        clock: Optional[Clock] = None,
    ) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_seconds = max(1.0, recovery_seconds)
        self.clock: Clock = clock or SystemClock()
        self._state: CircuitState = CircuitState.CLOSED
        self._failures: int = 0
        self._opened_at: Optional[datetime] = None

    @property
    def state(self) -> CircuitState:
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            if self.clock.now() >= self._opened_at + timedelta(seconds=self.recovery_seconds):
                self._state = CircuitState.HALF_OPEN
        return self._state

    @property
    def failures(self) -> int:
        return self._failures

    def allow_request(self) -> bool:
        return self.state in (CircuitState.CLOSED, CircuitState.HALF_OPEN)

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._state = CircuitState.CLOSED

    def record_failure(self, *, force_open: bool = False) -> None:
        self._failures += 1
        if force_open or self._state == CircuitState.HALF_OPEN or self._failures >= self.failure_threshold:
            self._state = CircuitState.OPEN
            self._opened_at = self.clock.now()

    def reset(self) -> None:
        self.record_success()
